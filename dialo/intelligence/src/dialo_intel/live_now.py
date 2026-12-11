"""Home's "Live now": the person's own notetakers in meetings right now, each with what it is doing and a link
straight to the transcript. One waiting in a lobby, or needing help, says so first. Pure."""
from __future__ import annotations

from dialo_intel.engine_client import LIVE_STATUSES, parse_time
from dialo_intel.meeting_view import live_banner, row_title, status_label


def live_now(rows: list[dict], bot_name: str, tz=None) -> list[dict]:
    """The live runs among the person's recent meetings, the ones that need them first, then the newest."""
    found = []
    for row in rows:
        status = str((row or {}).get("status") or "").lower() if isinstance(row, dict) else ""
        if status not in LIVE_STATUSES or row.get("id") is None:
            continue
        banner = live_banner(status, row.get("platform"), bot_name)
        found.append({"id": int(row["id"]), "title": row_title(row, tz=tz), "state": status_label(status),
                      "note": banner["text"], "warn": banner["warn"], "since": parse_time(row.get("start_time")),
                      "href": f"/meetings/{int(row['id'])}#transcript"})
    return sorted(found, key=lambda r: (not r["warn"], -r["id"]))

