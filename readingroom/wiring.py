"""The configuration and the service graph — built ONCE, for every surface.

THIS MODULE EXISTS BECAUSE A SECOND WIRING IS A SECOND LIFECYCLE. The CLI's first cut built its own
`IdentityService(...)` beside the server's and read `MNEM_GENESIS` for the chain id, an env var the
server has never read and that appears nowhere else in this repo. The consequence was not a style
problem: on a machine configured exactly as `docs/config.md` documents, the web status bar named the
operator and `mnem whoami` said there was none. A test comparing the two constructors would have had
to be written, kept, and trusted; one constructor needs none of that.

So: `Config.from_env()` is the ONLY reader of this app's environment, and `Core` is the ONLY builder
of the services both surfaces share. `server.py` and `cli.py` each call them and add their own layer
on top — routes there, verbs here.

Deliberately free of FastAPI, jinja2 and uvicorn: `mnem --help` should not import a web stack, and a
`mnem doctor` run on a broken checkout should reach its first refusal rather than an ImportError.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

#: The deployment genesis, which
#: `IdentityService.bound_archive()` needs to pick THIS deployment's operator out of several joined
#: archives. Named here once; `docs/config.md` documents it under this name and no other.
ENV_CHAIN_ID = "MNEM_CHAIN_ID"
#: The operator's workspace — join packets, worktrees, caches.
ENV_DATA_DIR = "MNEM_ROOM_DATA_DIR"
#: The arann CLI the room calls for an archive that runs on this machine (readingroom/arann.py, A6). The room's
#: own setting: an archive's join response never names a program for the room to run.
ENV_ARANN = "MNEM_ARANN"
#: Where arann keeps its deployments, passed through to the arann CLI when set (arann's own variable).
ENV_ARANN_HOME = "ARANN_HOME"
#: Where "Try mnembyte" sends the person (readingroom/mnembyte_offer.py): mnembyte.net unless set, e.g. to a staging
#: mnembyte. Only scheme, host and path are kept; the room adds a fixed page path and nothing else.
ENV_MNEMBYTE_URL = "MNEM_MNEMBYTE_URL"
#: AGENT ENVIRONMENTS (readingroom/environments.py, docs/agent-environments.md): where the agents' folders live
#: (default ~/.mnem-agents), where Claude keeps scheduled tasks (read only, for the schedule state), the agent folder
#: THIS room serves when it is an agent's room (set by that folder's bin/env), and the person's own room, which an
#: agent's room links back to.
ENV_AGENTS_DIR = "MNEM_AGENTS_DIR"
ENV_SCHEDULED_TASKS_DIR = "MNEM_SCHEDULED_TASKS_DIR"
ENV_AGENT_ENV = "MNEM_AGENT_ENV"
#: Where archive environments live, one folder each (default ~/mnem-archives, the `ops/run-archive.py` convention); read by
#: the environment check and reminder (readingroom/environment_check.py), which only stats and never opens a key.
ENV_ARCHIVES_HOME = "MNEM_ARCHIVES_HOME"
ENV_HOME_ROOM_URL = "MNEM_HOME_ROOM_URL"


@dataclass
class Config:
    """Everything the server needs to run. The env contract is the same one every mnem tool
    speaks (kilai's): index/media/relay endpoints + vault-held identity — which is what keeps
    this app deployable later via deploy_service with no code change."""
    chain_id: Optional[str] = None          # deployment genesis (whoami)
    data_dir: str = "~/.mnem-reading-room"  # join workspaces + worktrees + caches
    host: str = "127.0.0.1"
    port: int = 8377
    arann_cli: Optional[str] = None         # MNEM_ARANN — else `arann` on PATH
    arann_home: Optional[str] = None        # ARANN_HOME — passed through to arann
    mnembyte_url: Optional[str] = None      # MNEM_MNEMBYTE_URL — else https://mnembyte.net
    # None (a Config built by hand, as tests do) keeps both under the data dir; from_env gives the real defaults
    agents_dir: Optional[str] = None        # MNEM_AGENTS_DIR — else ~/.mnem-agents
    scheduled_tasks_dir: Optional[str] = None   # MNEM_SCHEDULED_TASKS_DIR — else ~/.claude/scheduled-tasks (read only)
    archives_dir: Optional[str] = None      # MNEM_ARCHIVES_HOME — else ~/mnem-archives (None: no archive environments are scanned)
    agent_env: Optional[str] = None         # MNEM_AGENT_ENV — set only in an agent's room
    home_room_url: Optional[str] = None     # MNEM_HOME_ROOM_URL — the person's room, from an agent's room
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, **overrides) -> "Config":
        """THE environment read. Every surface calls this one, so an env var this app honours is a
        var it honours everywhere — there is no second place for one to be honoured differently, or
        for a name that exists nowhere else to survive being typed."""
        cfg = cls(chain_id=os.environ.get(ENV_CHAIN_ID) or None,
                  data_dir=os.environ.get(ENV_DATA_DIR) or cls.data_dir,
                arann_cli=os.environ.get(ENV_ARANN) or None,
                arann_home=os.environ.get(ENV_ARANN_HOME) or None,
                mnembyte_url=os.environ.get(ENV_MNEMBYTE_URL) or None,
                agents_dir=os.environ.get(ENV_AGENTS_DIR) or "~/.mnem-agents",
                scheduled_tasks_dir=os.environ.get(ENV_SCHEDULED_TASKS_DIR) or "~/.claude/scheduled-tasks",
                archives_dir=os.environ.get(ENV_ARCHIVES_HOME) or "~/mnem-archives",
                agent_env=os.environ.get(ENV_AGENT_ENV) or None,
                home_room_url=os.environ.get(ENV_HOME_ROOM_URL) or None)
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    @property
    def resolved_data_dir(self) -> str:
        return os.path.expanduser(self.data_dir)


class Core:
    """The services a Reading Room has, however it is being driven. Built lazily: `mnem doctor` on a
    machine with no archivist checkout must reach its reading rather than an import error, and no
    command should pay for a service it does not touch.

    One `JoinService`, because the
    identity and book services must agree about which workspaces exist."""

    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config or Config.from_env()
        self._join = None
        self._identity = None
        self._books = None

    @property
    def join(self):
        if self._join is None:
            from .session import JoinService
            self._join = JoinService(self.config.resolved_data_dir)
        return self._join

    @property
    def identity(self):
        if self._identity is None:
            from .identity import IdentityService
            self._identity = IdentityService(self.join,
                                             chain_id=self.config.chain_id,
                                             chain=self.config.extra.get("chain"))
        return self._identity

    @property
    def books(self):
        if self._books is None:
            from .books import BookService
            self._books = BookService(self.config.resolved_data_dir, self.join,
                                      stacks=self.config.extra.get("stacks"),
                                      index_client=self.config.extra.get("index_client"))
        return self._books

    def close(self) -> None:
        """Release what holds a thread. A LONG-LIVED SERVER NEVER NOTICES THIS; a CLI cannot exit
        without it — `IdentityService` keeps a `ThreadPoolExecutor` for the balance dial, and
        `concurrent.futures` joins its workers at interpreter exit, so a process that has called
        `identity()` once sits at the exit barrier for as long as a blackholed RPC keeps the worker
        (measured: 39s on one dial, and unbounded on a silently dropped socket)."""
        if self._identity is not None:
            self._identity.close()
