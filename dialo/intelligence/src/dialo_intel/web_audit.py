"""The audit log page, for admins (audit_log.py): every event, newest first and a page at a time, filtered by person,
action, meeting and dates (days in the admin's own time zone), and the same rows as a CSV file (each export is itself on record, with
its filters). Everyone else gets 403.
"""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from dialo_intel.audit_log import EXPORTED_AUDIT_LOG, KEEP_DAYS, parse_filter, record, to_csv
from dialo_intel.user_tz import request_zone
from dialo_intel.web_common import Pages, require

PAGE_ROWS = 100
CSV_MAX_ROWS = 50_000


def audit_router(service, accounts, settings, page: Pages, access) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/audit", response_class=HTMLResponse)
    def audit_page(request: Request, person: str = "", action: str = "", meeting: str = "", start: str = "",
                   end: str = "", before: str = ""):
        require(request, "users.manage")
        where = parse_filter(person, action, meeting, start, end)
        before_id = int(before) if before.isascii() and before.isdigit() and len(before) < 19 else None
        found = accounts.users.search_audit(where, zone=request_zone(request), before_id=before_id,
                                            limit=PAGE_ROWS + 1)
        shown = found[:PAGE_ROWS]
        older = urlencode({**where.params(), "before": shown[-1]["id"]}) if len(found) > PAGE_ROWS else ""
        return page(request, "audit.html", rows=shown, where=where, actions=accounts.users.audit_actions(),
                    people=sorted(u.email for u in accounts.users.all()), csv_query=urlencode(where.params()),
                    older=older, keep_days=KEEP_DAYS)

    @router.get("/admin/audit.csv")
    def audit_csv(request: Request, person: str = "", action: str = "", meeting: str = "", start: str = "",
                  end: str = ""):
        admin = require(request, "users.manage")
        where = parse_filter(person, action, meeting, start, end)
        rows = accounts.users.search_audit(where, zone=request_zone(request), limit=CSV_MAX_ROWS)
        record(accounts.users, admin, EXPORTED_AUDIT_LOG, target="audit log",
               detail=f"{len(rows)} row{'' if len(rows) == 1 else 's'}"
               + "".join(f", {k} {v}" for k, v in where.params().items()))
        return Response(to_csv(rows), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="dialo-audit-log.csv"',
                                 "Cache-Control": "no-store"})

    return router
