"""`GET /api/environments/status`: the environment check and the reminder (readingroom/environment_check.py). Read only,
the environments are only statted and no key of theirs is opened; the banner it feeds never blocks a page. Only where there is
no environment at all it also asks whether this room has joined an archive (`JoinService.has_joined`: the room's own records)."""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI

from . import environment_check as ec
from .environments import agents_capability, room_answers_as


def mount_environment_check(app: FastAPI, *, roots: Callable[[], list], scheduled_tasks_dir: str,
                            joined: Callable[[], bool]) -> None:
    @app.get("/api/environments/status")
    def environments_status():
        cap = agents_capability()
        out = ec.status(roots(), scheduled_tasks_dir=scheduled_tasks_dir, answers_as=room_answers_as,
                        unsupported=cap["note"] or None)
        out["agent_environments"] = cap
        # a person who is in no archive yet has nothing to run by itself: the line about making an environment waits
        if any(r["id"] in ("none", "unsupported") for r in out["reminders"]) and not joined():
            out["reminders"] = [r for r in out["reminders"] if r["id"] not in ("none", "unsupported")]
        return out
