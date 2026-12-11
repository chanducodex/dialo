"""Live notetakers (admins): every notetaker in a meeting right now, across everyone, with a stop button."""
from __future__ import annotations

from functools import partial

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.engine_fanout import CALL_TIMEOUT_S, fan_out
from dialo_intel.web_common import Pages, go, require

LATE = "Some people's notetakers didn't answer in time, so this list may be missing a few. It checks again shortly."


def live_router(accounts: Accounts, page: Pages) -> APIRouter:
    router = APIRouter(prefix="/admin/live")

    @router.get("", response_class=HTMLResponse)
    def live(request: Request):
        """Everyone's running notetakers, asked of every account at once (each call cut off at CALL_TIMEOUT_S, the
        page at PAGE_DEADLINE_S). The same problem (the engine is down for everyone) is shown once."""
        actor = require(request, "users.manage")
        people = [user for user in accounts.users.all() if user.active and user.engine_key]
        reads = fan_out([partial(lambda u: accounts.engine_for(u).running_bots(timeout=CALL_TIMEOUT_S), user)
                         for user in people])
        bots, problems = [], []
        for user, read in zip(people, reads):
            if not read.ok:
                problems.append(LATE if read.late else str(read.error))
                continue
            # the engine's row id is the meeting id (it has no `meeting_id` field)
            bots += [{**bot, "meeting_id": bot.get("id"), "user": user} for bot in read.value or []]
        return page(request, "live.html", bots=bots, problems=list(dict.fromkeys(problems)), me=actor)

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
