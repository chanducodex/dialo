"""The live call around the meeting page: each person's live-call choices on Profile (live notes in every call, the
lobby email, browser alerts), the team default for live notes (admins), the light state check a streaming live page
makes instead of fetching itself, and the planner's watcher (`live_watch`) for lobby alerts and live notes that start
by themselves."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse

from dialo_intel import audit_log
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.live_notes import LiveNotesRunner
from dialo_intel.live_prefs import LivePrefs
from dialo_intel.live_state import signature
from dialo_intel.live_watch import build_live_watch
from dialo_intel.meeting_view import live_banner
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user, go, require

HERE = "/profile"
CHOICES = {"on": True, "off": False, "default": None}


def live_call_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages, access,
                     runner: LiveNotesRunner, planner=None, notifier=None) -> APIRouter:
    router = APIRouter()
    prefs = LivePrefs(settings.data_dir / "dialo.db")
    if planner is not None and notifier is not None:        # the planner pass sees each person's live calls
        planner.watch = build_live_watch(settings, runner, notifier.store, prefs, notifier.mailer)
    mail_on = getattr(getattr(notifier, "mailer", None), "worker", None) is not None

    def choices(user) -> dict:
        chosen = prefs.live_notes_choice(user.id)
        return {"live_notes": prefs.live_notes_every_call(user.id), "chosen": chosen, "default": prefs.default_on(),
                "lobby_email": prefs.lobby_email(user.id), "mail_on": mail_on}

    def live_sig(meeting_id, status, busy, failure, stored) -> str:
        notes = runner.store.state(int(meeting_id)) if meeting_id is not None else None
        return signature(status, bool(busy), bool(failure), stored.analyzed_at if stored else None, notes,
                         datetime.now(timezone.utc))

    page.templates.env.globals.update(live_call_choices=choices, live_sig=live_sig,
                                      live_banner=lambda status, platform: live_banner(status, platform,
                                                                                       settings.bot_name))

    @router.post("/profile/live-call")
    def save(request: Request, live_notes: str = Form("default"), lobby_email: str = Form("")):
        user = current_user(request)
        prefs.set_live_notes(user.id, CHOICES.get(live_notes))
        prefs.set_lobby_email(user.id, lobby_email == "on")
        return go(HERE, message="Saved your live call choices.", anchor="#live-call")

    @router.post("/profile/live-call/default")
    def team_default(request: Request, on: str = Form("")):
        actor = require(request, "users.manage")
        prefs.set_default(on == "on")
        audit_log.record(accounts.users, actor, "changed the live notes default", target="live notes",
                         detail="on" if on == "on" else "off")
        return go(HERE, message="Saved the team default for live notes.", anchor="#live-call")

    @router.get("/meetings/{meeting_id}/live/state")
    def state(request: Request, meeting_id: int):
        """One engine read: the meeting's state token for a page that is streaming its transcript."""
        try:
            _engine, row = access(request, meeting_id)
        except EngineError as error:
            return JSONResponse({"error": "unavailable"}, status_code=404 if error.refused else 503)
        analysed = service.store.analyzed_times([meeting_id]).get(str(meeting_id))
        notes = runner.store.state(meeting_id)
        return {"sig": signature(row.get("status") or "", service.is_busy(meeting_id),
                                 bool(service.last_error.get(meeting_id, "")), analysed, notes,
                                 datetime.now(timezone.utc))}

    return router
