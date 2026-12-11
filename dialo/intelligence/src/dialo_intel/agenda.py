"""The agenda from the calendar invite, and what else the invite says about the call. Pure.

The engine keeps each invite's properties on the planned row's calendar sources (`event.component.properties`, and
`event.series_master` for a recurring meeting), or as a plain `description`. The organiser's text is read without the
join boilerplate Teams, Google Meet and Zoom add (links, dial-in numbers, passcodes), and only a real list counts as
an agenda: bulleted or numbered lines, the lines under an "Agenda" heading, or a "Topics: a; b; c" line. Prose is not
an agenda. When the engine leaves the invite out, every reader here answers "nothing known".
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urlparse

from dialo_intel.engine_client import parse_time

MAX_ITEMS = 12
MAX_ITEM_CHARS = 120
MAX_DESCRIPTION_CHARS = 20_000      # an agenda is read from this much of the invite, so any invite parses quickly
HEADINGS = re.compile(r"^\s*(agenda|topics|items to discuss|discussion points|to discuss)\s*:?\s*(.*)$", re.I)
BULLET = re.compile(r"^(?:[-*•–·▪●]|o(?=\s)|\(?\d{1,2}[.)]|\(?[a-hA-H][.)])\s+(\S.*)$")   # on a stripped line
URL = re.compile(r"https?://|<https?:|www\.", re.I)
PHONEISH = re.compile(r"^[\s+\d(),#*.\-]{6,}")
FENCE = re.compile(r"^\s*(_{8,}|-::~[:~-]*)\s*$")          # the lines Teams and Google Meet put around their block
RULE = re.compile(r"^\s*([-=*_~]\s*){3,}$")                  # any other horizontal rule: skipped, never a fence
BLOCK_START = re.compile(r"microsoft teams|join zoom meeting|inviting you to a scheduled zoom meeting|"
                         r"join with google meet", re.I)
BOILERPLATE = re.compile(r"meeting id|passcode|password:|dial[- ]in|dial by your location|one tap mobile|"
                         r"find (a|your) local number|phone conference id|for organizers|meeting options|"
                         r"org help|privacy and security|need help\?|join the meeting|join on your computer|"
                         r"join on the web|or dial|more phone numbers|learn more about meet|do not edit this section|"
                         r"\bpin:", re.I)
DURATION = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")
ICS_TIME = re.compile(r"^(\d{8})T(\d{6})(Z?)$")


# ---- reading the invite off the row -----------------------------------------------------------------------
def _data(row: dict) -> dict:
    data = row.get("data") if isinstance(row, dict) else None
    return data if isinstance(data, dict) else {}


def _components(row: dict) -> list[dict]:
    """Each calendar source's event, then its series master: the invite's property maps, best first."""
    found = []
    sources = _data(row).get("calendar_sources")
    for source in sources if isinstance(sources, list) else []:
        event = source.get("event") if isinstance(source, dict) else None
        if not isinstance(event, dict):
            continue
        for part in (event.get("component"), event.get("series_master")):
            props = part.get("properties") if isinstance(part, dict) else None
            if isinstance(props, dict):
                found.append(props)
    return found


def _property(row: dict, name: str) -> dict | None:
    for props in _components(row):
        values = props.get(name)
        if isinstance(values, list) and values and isinstance(values[0], dict) and values[0].get("value"):
            return values[0]
    return None


def _unescape(text: str) -> str:
    """iCalendar text escapes (\\n, \\, \\; \\\\) back to plain text."""
    marks = {"n": "\n", "N": "\n", ",": ",", ";": ";", "\\": "\\"}
    return re.sub(r"\\([nN,;\\])", lambda m: marks[m.group(1)], text).replace("\r\n", "\n").replace("\r", "\n")


def description_of(row: dict) -> str:
    """The invite's description as plain text ('' when the engine didn't pass it on)."""
    plain = _data(row).get("description")
    if isinstance(plain, str) and plain.strip():
        return _unescape(plain)
    found = _property(row, "DESCRIPTION")
    return _unescape(str(found["value"])) if found else ""


# ---- the agenda ---------------------------------------------------------------------------------------------
def _without_boilerplate(lines: list[str]) -> list[str]:
    """The organiser's own lines: a join block (opened by its fence or its first line, closed by the next fence, or
    running to the end, as Zoom's does) and any line with a link, a dial-in number or join wording are dropped."""
    kept, in_block, block_lines = [], False, 0
    for line in lines:
        if FENCE.match(line):
            if in_block and block_lines:
                in_block = False
            else:
                in_block, block_lines = True, 0
            continue
        if RULE.match(line):
            continue
        if BLOCK_START.search(line):
            in_block, block_lines = True, 0
        if in_block:
            block_lines += 1
            continue
        if URL.search(line) or BOILERPLATE.search(line) or PHONEISH.match(line):
            continue
        kept.append(line)
    return kept


def _clean(item: str) -> str:
    text = " ".join(item.split()).strip(" -:;,.")
    return text if len(text) <= MAX_ITEM_CHARS else text[: MAX_ITEM_CHARS - 1].rstrip() + "…"


def _inline(rest: str) -> list[str]:
    """Items on a heading's own line: 'a; b; c', or short comma-separated words."""
    parts = [p for p in (s.strip() for s in rest.split(";")) if p]
    if len(parts) == 1 and "," in parts[0]:
        pieces = [p.strip() for p in parts[0].split(",") if p.strip()]
        if all(len(p.split()) <= 5 for p in pieces):
            return pieces
    return parts


def _candidates(lines: list[str]) -> list[str]:
    found, under_heading = [], False
    for line in lines:
        if not line.strip():
            under_heading = False
            continue
        heading = HEADINGS.match(line)
        if heading:
            found += _inline(heading.group(2)) if heading.group(2).strip() else []
            under_heading = not heading.group(2).strip()
            continue
        bullet = BULLET.match(line.strip())
        if bullet:
            found.append(bullet.group(1))
        elif under_heading:
            found.append(line)
    return found


def parse_agenda(text: str | None) -> tuple[str, ...]:
    """The agenda items in the first MAX_DESCRIPTION_CHARS of an invite's description, in order, at most MAX_ITEMS,
    each once."""
    if not text:
        return ()
    items: list[str] = []
    for raw in _candidates(_without_boilerplate(_unescape(text[:MAX_DESCRIPTION_CHARS]).split("\n"))):
        item = _clean(raw)
        junk = URL.search(item) or PHONEISH.match(item)
        if item and not junk and item.lower() not in {i.lower() for i in items}:
            items.append(item)
        if len(items) == MAX_ITEMS:
            break
    return tuple(items)


def invite_agenda(row: dict) -> tuple[str, ...]:
    return parse_agenda(description_of(row))


def agenda_key(item: str) -> str:
    """A short, stable name for an agenda item: the same words give the same key, whoever reads them."""
    words = " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in item).split())
    return hashlib.sha1(words.encode("utf-8")).hexdigest()[:10]


# ---- when it ends ----------------------------------------------------------------------------------------------
def _ics_time(entry: dict | None) -> tuple[datetime, str] | None:
    """An ICS DATE-TIME as a naive datetime, with its zone name ('Z' for UTC, '' for floating)."""
    if entry is None:
        return None
    found = ICS_TIME.match(str(entry.get("value") or "").strip())
    if not found:
        return None
    when = datetime.strptime(found.group(1) + found.group(2), "%Y%m%d%H%M%S")
    params = entry.get("parameters") if isinstance(entry.get("parameters"), dict) else {}
    zone = "Z" if found.group(3) else str(params.get("TZID") or "")
    return when, zone


def _duration(text: str) -> timedelta | None:
    found = DURATION.match(str(text or "").strip())
    if not found or not any(found.groups()):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in found.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def _length(row: dict) -> timedelta | None:
    start, end = _ics_time(_property(row, "DTSTART")), _ics_time(_property(row, "DTEND"))
    if start and end and start[1] == end[1] and end[0] > start[0]:
        return end[0] - start[0]                 # one zone: the length needs no zone data
    found = _property(row, "DURATION")
    return _duration(found["value"]) if found else None


def scheduled_start(row: dict) -> datetime | None:
    return parse_time(_data(row).get("scheduled_at")) or parse_time(row.get("start_time"))


def scheduled_end(row: dict) -> datetime | None:
    """When the invite says the call ends (UTC), or None when that isn't known."""
    data = _data(row)
    for name in ("scheduled_end", "end_at", "ends_at"):
        stated = parse_time(data.get(name))
        if stated is not None:
            return stated
    start, length = scheduled_start(row), _length(row)
    return start + length if start is not None and length is not None else None


# ---- who hosts it -------------------------------------------------------------------------------------------
def _organizer(row: dict) -> str:
    data = _data(row)
    named = data.get("organizer")
    email = named.get("email") if isinstance(named, dict) else named if isinstance(named, str) else None
    email = email or data.get("organizer_email")
    if not email:
        found = _property(row, "ORGANIZER")
        email = found["value"] if found else ""
    email = str(email or "").strip().lower()
    return email[7:] if email.startswith("mailto:") else email


def teams_tenant(url: str) -> str:
    """The organiser's Microsoft tenant id from a Teams meeting link ('' for links that don't carry one)."""
    query = parse_qs(urlparse(url or "").query)
    for raw in query.get("context", []):
        try:
            context = json.loads(unquote(raw))
        except ValueError:
            continue
        if isinstance(context, dict) and context.get("Tid"):
            return str(context["Tid"]).lower()
    return ""


def _join_url(row: dict) -> str:
    return str(row.get("constructed_meeting_url") or _data(row).get("constructed_meeting_url") or "")


def host_outside(row: dict, own_domains: frozenset[str], own_tenant: str = "") -> bool | None:
    """Whether another company hosts the meeting: by the organiser's email, else by the Teams link's tenant.
    None when neither says."""
    email = _organizer(row)
    if "@" in email:
        domain = email.rsplit("@", 1)[1]
        return not any(domain == d or domain.endswith("." + d) for d in own_domains)
    tenant = teams_tenant(_join_url(row))
    if tenant and own_tenant:
        return tenant != own_tenant.lower()
    return None

