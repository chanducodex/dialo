"""A database that stays locked past its busy timeout: the request answers 503 with Retry-After (the browser or script
tries again shortly) instead of an error page. Any other database error is a real fault and is left to fail loudly.

Installed as the outermost middleware, so it also covers the session lookup every request makes first.
"""
from __future__ import annotations

import logging
import sqlite3

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from dialo_intel.log_redact import endpoint
from dialo_intel.web_common import SECURITY_HEADERS

log = logging.getLogger("dialo.web")
RETRY_AFTER_S = 5
BUSY = "Dialo is busy right now. Try again in a few seconds."
BUSY_PAGE = f"<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><title>Dialo is busy</title><p>{BUSY}</p></html>"


def is_locked(error: BaseException) -> bool:
    """A lock wait that ran out ("database is locked", "database table is locked", SQLITE_BUSY)."""
    text = str(error).lower()
    return isinstance(error, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


def busy_response(request: Request) -> Response:
    headers = {**SECURITY_HEADERS, "Retry-After": str(RETRY_AFTER_S), "Cache-Control": "no-store"}
    if "text/html" in request.headers.get("accept", "").lower():
        return HTMLResponse(BUSY_PAGE, status_code=503, headers=headers)
    return JSONResponse({"error": BUSY}, status_code=503, headers=headers)


def install_db_busy(app: FastAPI) -> None:
    @app.middleware("http")
    async def busy_database(request: Request, call_next):
        try:
            return await call_next(request)
        except sqlite3.OperationalError as error:
            if not is_locked(error):
                raise
            log.warning("database busy: %s %s answered 503", request.method, endpoint(request.url.path))
            return busy_response(request)
