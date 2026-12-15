"""`GET /api/environments/status`: the environment check and the reminder (readingroom/environment_check.py). Read only,
stat only, no key opened; the banner it feeds never blocks a page."""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI

from . import environment_check as ec
from .environments import room_answers_as


def mount_environment_check(app: FastAPI, *, roots: Callable[[], list], scheduled_tasks_dir: str) -> None:
    @app.get("/api/environments/status")
    def environments_status():
        return ec.status(roots(), scheduled_tasks_dir=scheduled_tasks_dir, answers_as=room_answers_as)
