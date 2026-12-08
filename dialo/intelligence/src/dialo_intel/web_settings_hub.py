"""GET /settings: the Settings hub. One card per settings page, in two groups: the person's own settings, then
the admin tools. A card shows only to people who hold the permission its page checks (web_common.SETTINGS)."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel.web_common import current_user, settings_groups


def settings_hub_router(service, accounts, settings, page, access) -> APIRouter:
    router = APIRouter()

    @router.get("/settings", response_class=HTMLResponse)
    def hub(request: Request):
        return page(request, "settings_hub.html", groups=settings_groups(current_user(request)))

    return router
