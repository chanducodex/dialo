"""Live notetakers (admins): every notetaker in a meeting right now, across everyone, with a stop button."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.web_common import Pages, go, require


def live_router(accounts: Accounts, page: Pages) -> APIRouter:
    router = APIRouter(prefix="/admin/live")

    @router.get("", response_class=HTMLResponse)
    def live(request: Request):
        actor = require(request, "users.manage")
        bots, problems = [], []
        for user in accounts.users.all():
            if not (user.active and user.engine_key):
                continue
            try:
                running = accounts.engine_for(user).running_bots()
            except EngineError as error:
                problems.append(str(error))
                if not error.refused:
                    break                      # the engine is down for everyone
                continue
            # the engine's row id is the meeting id (it has no `meeting_id` field)
            bots += [{**bot, "meeting_id": bot.get("id"), "user": user} for bot in running]
        return page(request, "live.html", bots=bots, problems=problems, me=actor)

    @router.post("/stop")
    def stop(request: Request, user_id: int = Form(...), meeting_id: int = Form(...)):
        actor = require(request, "users.manage")
        owner = accounts.users.by_id(user_id)
        if owner is None or not owner.active:
            return go("/admin/live", error="No such person.")
        try:
            engine = accounts.engine_for(owner)
            ref = meeting_ref(engine.meeting(meeting_id))
            engine.stop_bot(ref.platform, ref.native_id)
        except EngineError as error:
            return go("/admin/live", error=str(error))
        accounts.users.log(actor.email, "stopped a notetaker", owner.email, f"meeting {meeting_id}")
        return go("/admin/live", message=f"The notetaker is leaving {owner.display_name}'s meeting.")

    return router
