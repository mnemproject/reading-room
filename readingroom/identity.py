"""The bound operator's identity for the status bar: address + free
balance (`System.Account.data.free`), read through the archivist's OWN
`MnembookClient.free_balance` — no balance-integration code lives here.

Same-origin, and degrades exactly like the chain panel: a node-less (relay-only) operator, an
unreachable RPC, a missing `.[live]` extra, or no bound archive at all all read as
`{available: false, error: why}` — never a 500, never a blank that reads the same as broken.

MAI is the chain's token, 10**12 plancks to the unit.
"""
from __future__ import annotations

import threading as _threading

from typing import Any, Callable, Optional

from .session import JoinService

MAI = 10 ** 12  # plancks per MAI — the deployment token scale
_BALANCE_DEADLINE = 6.0  # seconds — a blackholed RPC must never hold the shared panel hostage
_HEAD_DEADLINE = 4.0     # the block reading is cheaper and more often on the critical path


def format_mai(plancks: int) -> str:
    """Plancks -> a human MAI string, exact (no float): `0 MAI`, `12.5 MAI`, `1,234.5 MAI`,
    `0.000000000001 MAI`. Trailing zeros in the fraction are trimmed; the whole part is grouped."""
    plancks = int(plancks)
    sign = "-" if plancks < 0 else ""
    plancks = abs(plancks)
    whole, frac = divmod(plancks, MAI)
    if frac == 0:
        return f"{sign}{whole:,} MAI"
    return f"{sign}{whole:,}.{f'{frac:012d}'.rstrip('0')} MAI"


class DialTimeout(Exception):
    """A dial did not answer inside its deadline. The call is ABANDONED, never cancelled — nothing can
    interrupt a thread blocked in a socket read — so the deadline bounds what the caller waits for and
    the thread is left to die with the process."""


class _Dialer:
    """Run a blocking chain call under a deadline, on a thread that CANNOT hold the process open.

    WHY NOT `ThreadPoolExecutor`, which is what this was: its workers are non-daemon and
    `concurrent.futures.thread` registers an atexit hook that JOINS every one of them at interpreter
    exit. `shutdown(wait=False, cancel_futures=True)` does not help — cancellation only reaches futures
    that have not started, and the one that matters has started and is sitting in a socket read. So a
    long-lived server never noticed, and a CLI that dialled a blackholed RPC printed its answer at 6s
    (the deadline, correctly honoured) and then sat at the exit barrier: measured 39s against one
    unreachable node, and unbounded against a silently dropped socket, which is the shape
    `half-open-ws-read-timeout` describes. A daemon thread is not joined and does not outlive the
    process.

    THE IN-FLIGHT BOUND IS KEPT, and for the same reason the pool's `max_workers=2` was: an archive
    whose node is hung must not accumulate a thread per poll. A dial that never returns never releases
    its permit, so the second hung node's dials fail fast instead of piling up — degraded, which is what
    the caller renders anyway."""

    def __init__(self, max_inflight: int = 2) -> None:
        self._permits = _threading.Semaphore(max_inflight)

    def __call__(self, fn, timeout: float):
        if not self._permits.acquire(blocking=False):
            raise DialTimeout("every dial slot is held by a node that has not answered")
        box: dict = {}
        done = _threading.Event()

        def run() -> None:
            try:
                box["value"] = fn()
            except BaseException as e:   # noqa: BLE001 — carried to the caller verbatim
                box["error"] = e
            finally:
                self._permits.release()
                done.set()

        try:
            _threading.Thread(target=run, name="rr-chain", daemon=True).start()
        except BaseException:
            # THE PERMIT IS RELEASED BY `run`'s `finally`, which never executes if the thread was
            # never started. `RuntimeError: can't start new thread` would otherwise hold that slot
            # for the life of the process — twice, and every later dial degrades forever.
            self._permits.release()
            raise
        if not done.wait(timeout):
            raise DialTimeout("the node RPC did not answer inside the deadline")
        if "error" in box:
            raise box["error"]
        return box["value"]


class IdentityService:
    """Which operator is bound to THIS deployment, and what does the chain say they hold.

    `chain(archive) -> client` is injectable (the app's provider convention, like BookService's
    `stacks`/`index_client`): the default dials the archive's own node RPC; the test injects the
    deployment's real `MnembookClient` over the faithful chain double. Either way the balance is
    read by the SAME `free_balance` the archivist funds agents with — mocking mnem is never needed.
    """

    def __init__(self, join: JoinService,
                 chain_id: Optional[str] = None,
                 chain: Optional[Callable[[str], Any]] = None):
        self.join = join
        self.chain_id = chain_id
        self._chain = chain or self._connect_rpc
        # the default client DIALS the archive's node; an injected one (a test's chain double) needs no network,
        # so only the default path asks whether the node is reachable from here at all
        self._dials_node = chain is None
        self._rpc_clients: dict = {}
        self._cache: dict = {}       # archive-or-None → (monotonic_ts, payload); a node dial per poll would be wasteful
        self._head_cache: dict = {}
        # TWO dials in flight — one for the balance, one for the block reading — each bounded by its
        # deadline so /api/chain always returns promptly; a hung dial holds one slot, and the 15s caches
        # below stop us piling more onto it.
        self._dial = _Dialer(max_inflight=2)

    def close(self) -> None:
        """Drop the caches. THE DIALS NEED NO CLOSING — `_Dialer` runs them on daemon threads precisely
        so that nothing here has to be shut down for a process to exit; see its docstring for what the
        executor this replaced did instead."""
        self._cache.clear()
        self._head_cache.clear()

    # ------------------------------------------------------------------ which operator
    def bound_archive(self) -> Optional[str]:
        """The archive whose identity this deployment's status bar speaks for: the one whose join
        response carries THIS deployment's genesis; else, when there is exactly one workspace, that
        one (a freshly minted, not-yet-seated archive has an address but no genesis yet). Ambiguous
        (several archives, none matching) -> None: better silent than the wrong operator.

        ANY identity's response counts: the active one may be freshly minted and unseated (no genesis
        yet) while another identity of the same archive is seated on this chain — the archive is the
        same deployment either way."""
        deps = self.join.deployments()
        if not deps:
            return None
        if self.chain_id:
            for d in deps:
                try:
                    idents = self.join.identities(d)
                except Exception:  # noqa: BLE001 — one unreadable workspace is not every archive's answer
                    continue
                if any(self.join.join_response(d, i).get("genesis") == self.chain_id for i in idents):
                    return d
        return deps[0] if len(deps) == 1 else None

    # ------------------------------------------------------------------ the payload
    def _resolve(self, archive: Optional[str]) -> Optional[str]:
        """`archive` names the workspace to speak for (an archive-scoped page — the commit sheet, the
        browse spine — always knows its archive, so it must never depend on the status bar's guess);
        None falls back to `bound_archive`. An unknown name raises — a caller that mistypes an archive
        must read a refusal, not the identity of whichever archive happened to be bound."""
        if archive:
            if archive not in self.join.deployments():
                raise KeyError(f"no joined archive named {archive!r}")
            return archive
        return self.bound_archive()

    def _cache_key(self, archive: Optional[str]) -> tuple:
        """The caches are keyed by the identity acting on the resolved archive as well, so a switch
        is never answered from the previous identity's 15-second reading."""
        try:
            resolved = self._resolve(archive)
        except Exception:  # noqa: BLE001 — an unknown archive is not cached under anybody's identity
            return (archive, None)
        return (archive, self.join.active_identity(resolved) if resolved else None)

    def forget(self, archive: Optional[str] = None) -> None:
        """The next reading for `archive` asks, however fresh the last one is."""
        key = self._cache_key(archive)
        self._cache.pop(key, None)
        self._head_cache.pop(key, None)

    def identity(self, archive: Optional[str] = None) -> dict:
        import time
        key = self._cache_key(archive)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < 15:
            return cached[1]
        out = self._identity(archive)
        self._cache[key] = (time.monotonic(), out)
        return out

    def _identity(self, archive: Optional[str] = None) -> dict:
        try:
            archive = self._resolve(archive)
            if not archive:
                # several workspaces and none carries this deployment's genesis: the STATUS BAR has no
                # single operator to speak for. Say so — the sheet used to read this as a dead node.
                if not self.join.deployments():
                    return {"available": False}
                return {"available": False,
                        "error": "no bound identity — several archives are joined and none matches "
                                 "this deployment's chain; archive-scoped pages name their archive"}
            st = self.join.state(archive)
            address = st.get("address")
            if not address:
                return {"available": False, "archive": archive, "identity": st.get("identity"),
                        **({"error": st["error"]} if st.get("error") else {})}
            return {"available": True, "archive": archive, "identity": st.get("identity"),
                    "address": address,
                    "balance": self._balance(archive, address)}
        except Exception as e:  # noqa: BLE001 — a corrupt workspace file must not 500 the panel
            return {"available": False, "error": f"{type(e).__name__}: {e}"}

    def _private_node(self, archive: str) -> Optional[str]:
        """Why this room should not dial the archive's node, or None. A hosted archive's node sits inside its
        own network (Packet 2 names `ws://10.x…:9944`) and the room reaches the chain through the relay: a dial
        there only times out, every 15 s, holding a dial slot each time. An operator who CHOSE the rpc door (on
        that network, say) is dialed as before."""
        if not self._dials_node:
            return None
        from .books import _private_rpc, door_of
        # a workspace file that does not read is no verdict: the readings go on exactly as before (and say
        # their own error), rather than this check taking the address down with it
        try:
            resp = self.join.join_response(archive) or {}
            settings = self.join._read(archive, "settings.json") or {}
            if not isinstance(resp, dict) or not isinstance(settings, dict):
                return None
            private = bool(resp.get("rpc")) and _private_rpc(resp["rpc"]) and door_of(resp, settings) == "relay"
        except Exception:  # noqa: BLE001 — corrupt settings.json / join-response.json
            return None
        if private:
            return ("this archive's node is private to its deployment, and the room reaches the chain "
                    "through the relay")
        return None

    def _balance(self, archive: str, address: str) -> dict:
        """Read the free balance under a hard deadline: the dial (`_connect_rpc` -> a websocket
        with no connect timeout of its own) runs on the background worker, so a slow or blackholed
        RPC degrades here instead of stalling the shared `/api/chain` response. The 15s identity
        cache then holds this verdict, so a hung worker is asked at most once per window."""
        why = self._private_node(archive)
        if why:
            return {"available": False, "via": "relay", "error": "the balance is read from the node — " + why}
        try:
            plancks = self._dial(lambda: int(self._chain(archive).free_balance(address)),
                                 _BALANCE_DEADLINE)
        except DialTimeout:
            return {"available": False, "error": "balance read timed out — the node RPC is slow "
                    "or unreachable"}
        except Exception as e:  # noqa: BLE001 — relay-only, RST, missing [live] extra: degrade
            return {"available": False, "error": f"{type(e).__name__}: {e}"}
        return {"available": True, "plancks": plancks, "mai": format_mai(plancks)}

    # ------------------------------------------------------------------ the chain, directly
    def rpc_head(self, archive: Optional[str] = None) -> dict:
        """Where the chain is, read straight off the bound archive's own node — latest + finalized
        block numbers via the archivist's `MnembookClient.chain_head_number` / `finalized_head`.
        Degrading the same way: `{available: false, error}`. Cached 15s like the identity."""
        import time
        key = self._cache_key(archive)
        cached = self._head_cache.get(key)
        if cached and time.monotonic() - cached[0] < 15:
            return cached[1]
        out = self._rpc_head(archive)
        self._head_cache[key] = (time.monotonic(), out)
        return out

    def _rpc_head(self, archive: Optional[str] = None) -> dict:
        try:
            archive = self._resolve(archive)
            if not archive:
                return {"available": False}
            why = self._private_node(archive)
            if why:
                # said as what it is, not as an outage: the chain is reached, through the relay, and the
                # relay reports no block height (yet)
                return {"available": False, "via": "relay", "chain": archive, "error": why}

            def read():
                c = self._chain(archive)
                best = int(c.chain_head_number())
                fin = None
                try:
                    fin = int(c.finalized_head()[0])
                except Exception:  # noqa: BLE001 — finality is a bonus reading, never a blocker
                    pass
                return best, fin

            best, fin = self._dial(read, _HEAD_DEADLINE)
        except DialTimeout:
            return {"available": False, "error": "block read timed out — the node RPC is slow or "
                    "unreachable"}
        except Exception as e:  # noqa: BLE001 — relay-only, RST, missing [live] extra: degrade
            return {"available": False, "error": f"{type(e).__name__}: {e}"}
        return {"available": True, "block": best, "finalized": fin, "chain": archive,
                "rpc": self.join.join_response(archive).get("rpc")}

    def _connect_rpc(self, archive: str):
        """The default chain read client: dial the archive's OWN node RPC (Packet 2's `rpc`),
        cached per endpoint. A relay-only deployment names no `rpc` — the relay anchor does not
        expose `System.Account`, so balance is legitimately unavailable there."""
        rpc = self.join.join_response(archive).get("rpc")
        if not rpc:
            raise RuntimeError("this deployment gave you a relay anchor, not a node RPC — "
                               "System.Account is not on the relay; balance needs a node")
        cached = self._rpc_clients.get(archive)
        if cached is None or cached[0] != rpc:
            from mnembook.client import connect
            if cached is not None:  # endpoint changed under us: don't leak the old websocket
                close = getattr(cached[1], "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
            cached = self._rpc_clients[archive] = (rpc, connect(rpc))
        return cached[1]
