"""Settings → Data retention (admins), legal holds on meetings, the meeting page's "kept until" note, and the daily
retention run while the server is up.

The page sets the limits and the hold lists, lists the meetings on hold, shows what a run would delete (on request:
it reads every account's meetings) and the recent runs, and can run it now. A legal hold on one meeting is set from
its page by an admin who may act on it (private meetings stay private). Every change is on the audit log.
"""
from __future__ import annotations

import threading
from contextlib import asynccontextmanager

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import audit_log
from dialo_intel.engine_client import EngineError
from dialo_intel.retention import KINDS, LABELS, SUGGESTED, RetentionStore, is_held, limits_from_form, next_deletions
from dialo_intel.retention_job import build_job, retention_loop
from dialo_intel.user_tz import as_datetime
from dialo_intel.web_common import Pages, go, require
from dialo_intel.workers import start_watched

PAGE = "/settings/retention"
CHECK_EVERY_S = 3600                      # the loop looks every hour; a run happens once a day
CHANGED = "changed data retention"
HELD, LIFTED = "placed a legal hold", "lifted a legal hold"


def _detail(limits) -> str:
    days = ", ".join(f"{k} {limits.days(k) or 'kept'}" for k in KINDS)
    return f"{days}; holds on {len(limits.hold_domains)} domains, {len(limits.hold_emails)} addresses"


def retention_note(store: RetentionStore, meeting_id, ended, invited) -> dict | None:
    """What the meeting page says about keeping this meeting; None when nothing is ever deleted and it isn't held."""
    if meeting_id is None:
        return None
    limits, holds = store.limits(), store.holds()
    emails = [str(p.get("email") or "").lower() for p in invited or () if isinstance(p, dict)]
    held = is_held(int(meeting_id), emails, limits, holds)
    if not held and not limits.on:
        return None
    return {"held": held, "own_hold": int(meeting_id) in holds,
            "next": [] if held else next_deletions(as_datetime(ended), limits, store.done(), int(meeting_id))}


def retention_router(service, accounts, settings, page: Pages, access) -> APIRouter:
    store = RetentionStore.at(settings.data_dir)
    job = build_job(service, accounts, settings)
    page.templates.env.globals["retention_note"] = lambda mid, ended, invited: retention_note(store, mid, ended, invited)

    @asynccontextmanager
    async def lifespan(_app):
        """The daily run, in the real server only (tests and one-off commands switch background work off)."""
        done = threading.Event()
        if settings.auto_analyze:
            start_watched(_app, threading.Thread(target=retention_loop, args=(job, CHECK_EVERY_S, done), daemon=True,
                                                 name="dialo-retention"))
        try:
            yield
        finally:
            done.set()

    router = APIRouter(lifespan=lifespan)

    def show(request: Request, problem: str = "", preview=None, status_code: int = 200):
        return page(request, "retention.html", status_code=status_code, limits=store.limits(), kinds=KINDS,
                    labels=LABELS, suggested=SUGGESTED, holds=store.held_list(), runs=store.runs(limit=10),
                    preview=preview, problem=problem)

    @router.get(PAGE, response_class=HTMLResponse)
    def retention_page(request: Request, preview: str = ""):
        require(request, "users.manage")
        return show(request, preview=job.preview() if preview == "1" else None)

    @router.post(PAGE)
    def save(request: Request, recordings: str = Form(""), transcripts: str = Form(""), notes: str = Form(""),
             hold_domains: str = Form(""), hold_emails: str = Form("")):
        user = require(request, "users.manage")
        try:
            limits = limits_from_form(recordings=recordings, transcripts=transcripts, notes=notes,
                                      hold_domains=hold_domains, hold_emails=hold_emails)
        except ValueError as error:
            return show(request, problem=str(error), status_code=400)
        store.save_limits(limits)
        audit_log.record(accounts.users, user, CHANGED, target="data retention", detail=_detail(limits))
        return go(PAGE, message="Saved. The next daily run uses these limits." if limits.on
                  else "Saved. Every limit is off, so nothing is deleted.")

    @router.post(f"{PAGE}/run")
    def run_now(request: Request):
        user = require(request, "users.manage")
        if not store.limits().on:
            return go(PAGE, error="Every limit is off, so there is nothing to delete.")
        result = job.run(actor=user.email)
        if result.busy:
            return go(PAGE, error="A retention run is already running. Try again in a few minutes.")
        text = "; ".join(f"{LABELS[k]}: {n}" for k, n in result.deleted.items())
        return go(PAGE, message=f"Done. Deleted: {text}." if not result.failed
                  else f"Deleted: {text}. {result.failed} couldn't be deleted now; the next run tries again.")

    @router.post("/meetings/{meeting_id}/hold")
    def hold(request: Request, meeting_id: int, hold: str = Form("")):
        user = require(request, "users.manage")
        here = f"/meetings/{meeting_id}"
        try:
            access(request, meeting_id, write=True)          # the meeting exists and this admin may act on it
        except EngineError as error:
            return go("/", error="That meeting doesn't exist, or it isn't yours." if error.refused else str(error))
        if hold == "on":
            store.hold(meeting_id, user.email)
            audit_log.record(accounts.users, user, HELD, meeting_id)
            return go(here, message="This meeting is on legal hold: nothing about it is deleted.", anchor="#keeping")
        store.release(meeting_id)
        audit_log.record(accounts.users, user, LIFTED, meeting_id)
        return go(here, message="The legal hold is lifted.", anchor="#keeping")

    return router
