"""Profile: your time zone. Dialo follows your browser's zone until you choose one here; routines, weekly emails and
due dates use it."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Form, Request

from dialo_intel.accounts import Accounts
from dialo_intel.user_tz import MAX_NAME, zone_named, zones_known
from dialo_intel.web_common import current_user, go

HERE = "/profile"
log = logging.getLogger("dialo.time_zone")


def time_zone_router(accounts: Accounts) -> APIRouter:
    router = APIRouter()
    if not zones_known():
        log.warning("no time zone database on this machine: routines, emails and due dates use the server's zone")

    @router.post("/profile/time-zone")
    def save_time_zone(request: Request, zone: str = Form(""), automatic: str = Form("")):
        user = current_user(request)
        if automatic == "on":
            accounts.users.set_time_zone(user.id, user.time_zone, False)
            return go(HERE, message="Dialo follows your browser's time zone again.", anchor="#time-zone")
        if not zones_known():
            return go(HERE, error="This server has no list of time zones, so Dialo uses its own clock. Ask an admin.",
                      anchor="#time-zone")
        name = zone.strip()[:MAX_NAME + 1]
        if zone_named(name) is None:
            return go(HERE, error="That isn't a time zone name. Pick one from the list, like Asia/Kolkata.",
                      anchor="#time-zone")
        accounts.users.set_time_zone(user.id, name, True)
        return go(HERE, message=f"Your time zone is {name}.", anchor="#time-zone")

    return router
