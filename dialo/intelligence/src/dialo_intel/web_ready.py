"""/readyz: can this Dialo do its work right now? 200 when its database takes a write lock within 2 s, the meeting
engine's gateway answers within 2 s, and no background loop has stalled; 503 otherwise.

It opens without a session (Docker's health check and an outside uptime monitor call it) and shows only check
names, pass or fail, timings, error class names and loop names (without meeting ids): never an address, a path or a
secret. Answers are reused for a few seconds, so calling it often can't load the engine or the database, and a
caller never waits behind a check that is already running.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from dialo_intel import health_probe, heartbeat
from dialo_intel.config import Settings

READY_PATH = "/readyz"
DB_TIMEOUT_S = 2.0
ENGINE_TIMEOUT_S = 2.0
CACHE_S = 5.0
MEETING_ID = re.compile(r"\s+\d+$")


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def check_database(path: Path, timeout_s: float) -> dict:
    """The database opens and a write could start within the time limit (a locked database fails here)."""
    started = time.monotonic()
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=timeout_s, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("SELECT 1").fetchone()
            db.execute("ROLLBACK")
        finally:
            db.close()
    except sqlite3.Error as error:
        return {"ok": False, "ms": _ms(started), "error": error.__class__.__name__}
    return {"ok": True, "ms": _ms(started)}


def check_engine(settings: Settings, timeout_s: float) -> dict:
    report = health_probe.probe(settings.engine_url.rstrip("/") + "/health", timeout_s=timeout_s)
    found = {"ok": report.ok, "ms": report.ms}
    return found if report.ok else {**found, "error": report.error or f"HTTP {report.status}"}


def _public_name(name: str) -> str:
    """A loop's name without the meeting it works on ("live notes 42" -> "live notes"): /readyz is public."""
    return MEETING_ID.sub("", name)


def check_loops() -> dict:
    stalled = sorted({_public_name(b.name) for b in heartbeat.HEARTBEATS.stale()})
    return {"ok": not stalled, "stalled": stalled}


def readiness(settings: Settings) -> dict:
    checks = {"database": check_database(settings.data_dir / "dialo.db", DB_TIMEOUT_S),
              "engine": check_engine(settings, ENGINE_TIMEOUT_S),
              "loops": check_loops()}
    return {"ok": all(c["ok"] for c in checks.values()), "checks": checks}


def ready_router(settings: Settings) -> APIRouter:
    router = APIRouter()
    lock = threading.Lock()
    last: tuple[float, dict] | None = None       # the latest answer and when, reused for CACHE_S

    def fresh() -> bool:
        return last is not None and time.monotonic() - last[0] < CACHE_S

    def answer() -> dict:
        """One check at a time. While it runs, other callers get the previous answer at once instead of each holding
        a worker thread until it ends (the route is public); only the very first callers wait for one."""
        nonlocal last
        if fresh():
            return last[1]
        if not lock.acquire(blocking=last is None):
            return last[1]
        try:
            if not fresh():
                last = (time.monotonic(), readiness(settings))
            return last[1]
        finally:
            lock.release()

    @router.get(READY_PATH, include_in_schema=False)
    def readyz():
        result = answer()
        return JSONResponse(result, status_code=200 if result["ok"] else 503)

    return router
