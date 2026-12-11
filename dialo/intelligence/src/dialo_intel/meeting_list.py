"""The Meetings list's pages and its search.

Your own recordings are read from the engine a whole engine page (100 rows) at a time, as far back as the page
being shown needs; a search or filter reads your latest SEARCH_ROWS. Colleagues' recordings on the Team list come
from Dialo's own table of remembered meetings (the background pass keeps it fresh), so the list never asks the
engine once per person. Pages count recordings, newest first, PAGE_SIZE to a page.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Callable
from urllib.parse import urlencode

from dialo_intel import meeting_view as view
from dialo_intel.engine_client import EngineClient

PAGE_SIZE = 50
ENGINE_PAGE = 100            # the most rows the engine returns at once
SEARCH_ROWS = 500            # how many of your latest recordings a search or filter reads
MAX_PAGE = 200
MAX_ENGINE_READS = MAX_PAGE * PAGE_SIZE // ENGINE_PAGE + 20      # a bound however many calendar rows come first


@dataclass(frozen=True)
class Paging:
    page: int
    first: int               # position of the first recording shown (1-based; 0 on an empty page)
    last: int
    total: int | None        # how many there are, when every one was read; None while older ones remain unread
    older_href: str = ""
    newer_href: str = ""
    searched: int = 0        # a search that couldn't read every recording: how many of the latest it read


def page_number(raw: str) -> int:
    """The page asked for in the URL: a whole number from 1 (plain digits 0-9; a longer one than any page is the
    last), anything else is the first page."""
    text = (raw or "").strip()
    if not (text.isascii() and text.isdigit()):
        return 1
    return MAX_PAGE if len(text) > len(str(MAX_PAGE)) else min(MAX_PAGE, max(1, int(text)))


def rows_wanted(page: int, searching: bool) -> int:
    """How many of the newest rows a page needs: one past its end (to know whether older ones exist), or a
    search's whole window."""
    return SEARCH_ROWS if searching else page * PAGE_SIZE + 1


def read_runs(engine: EngineClient, wanted: int, counts: Callable[[dict], bool] = lambda row: True,
              ) -> tuple[list[dict], bool]:
    """The newest rows, whole engine pages at a time, until `wanted` of them `counts` (the engine lists calendar
    meetings among the recordings, and those don't fill a page); and whether the engine has more. A row the
    engine sends twice (its list moved while being read) is kept once, and a page of nothing new ends the read."""
    rows: list[dict] = []
    seen: set = set()
    sent = 0
    for _ in range(MAX_ENGINE_READS):
        if sum(1 for row in rows if counts(row)) >= wanted:
            return rows, True
        batch = engine.meetings(limit=ENGINE_PAGE, offset=sent)
        sent += len(batch)
        fresh = [row for row in batch if row.get("id") is None or row.get("id") not in seen]
        if batch and not fresh:
            return rows, False                   # the same rows again: the engine isn't paging
        seen.update(row.get("id") for row in fresh)
        rows += fresh
        if len(batch) < ENGINE_PAGE:
            return rows, False
    return rows, True


def colleague_accounts(users, user) -> frozenset[int]:
    """The engine accounts whose meetings the Team list shows: everyone else who is on and can be read."""
    return frozenset(u.engine_user_id for u in users if u.id != user.id and u.active and u.engine_key
                     and u.engine_user_id is not None)


def team_rows(store, privacy, user, owners, wanted: int, skip_statuses) -> tuple[list[dict], bool]:
    """Colleagues' newest rows from Dialo's table, minus private meetings this person wasn't part of; and whether
    the table holds more. Private meetings are few: reading that many more still fills the page once they're out."""
    limit = wanted + len(privacy.private.private_ids())
    rows = store.remembered(owners, limit, skip_statuses)
    return privacy.rows(user, rows), len(rows) >= limit


def shown_status(row: dict) -> str:
    """The status the list shows: a calendar meeting nobody recorded is "not_recorded"."""
    return "not_recorded" if row.get("dialo_reason") else view.display_status(row)


def list_title(row: dict, ai_titles: dict) -> str:
    """The title the list shows. A calendar meeting nobody recorded never borrows an AI title: its row id may
    belong to a later recording."""
    return view.row_title(row, None if row.get("dialo_reason") else ai_titles)


def search(rows: list[dict], query: str, platform: str, status: str, ai_titles: dict) -> list[dict]:
    """The rows that match the list's search box and filters, by what the list shows for them."""
    return [r for r in rows if view.matches(r, query, platform, status, shown_status(r), list_title(r, ai_titles))]


def page_link(team: bool, q: str, platform: str, status: str) -> Callable[[int], str]:
    """The list's address for another page, keeping the scope, search and filters."""
    kept = {k: v for k, v in (("scope", "team" if team else ""), ("q", q), ("platform", platform),
                              ("status", status)) if v}
    return lambda page: "/?" + urlencode({**kept, "page": page})


def one_page(rows: list[dict], page: int, more: bool, link: Callable[[int], str],
             capped: bool = False) -> tuple[list[dict], Paging]:
    """The page's slice of `rows` (newest first). `more`: older rows exist that weren't read. A page past the end
    shows the last one."""
    if not more:
        page = min(page, max(1, ceil(len(rows) / PAGE_SIZE)))
    start = (page - 1) * PAGE_SIZE
    chunk = rows[start:start + PAGE_SIZE]
    older = more or len(rows) > start + PAGE_SIZE
    return chunk, Paging(page=page, first=start + 1 if chunk else 0, last=start + len(chunk),
                         total=None if more else len(rows), older_href=link(page + 1) if older else "",
                         newer_href=link(page - 1) if page > 1 else "", searched=SEARCH_ROWS if capped else 0)
