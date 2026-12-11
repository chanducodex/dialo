"""The public home page: what a signed-out visitor sees at "/", before sign-in. Signed-in people never match this
route, so "/" stays their Meetings list. The page is static: it reads nothing from a session or the engine."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from starlette.routing import Match

from dialo_intel.web_common import Pages

LANDING_PATH = "/"


class SignedOutRoute(APIRoute):
    """A route that only matches while nobody is signed in (the frame sets scope state "user" for a valid session),
    so the next router's route for the same path keeps serving signed-in people."""

    def matches(self, scope):
        match, child_scope = super().matches(scope)
        if match == Match.FULL and (scope.get("state") or {}).get("user") is not None:
            return Match.NONE, {}
        return match, child_scope


def landing_router(page: Pages) -> APIRouter:
    router = APIRouter(route_class=SignedOutRoute)

    @router.get(LANDING_PATH, response_class=HTMLResponse, include_in_schema=False)
    def landing(request: Request):
        return page.templates.TemplateResponse(request, "landing.html", {})

    return router
