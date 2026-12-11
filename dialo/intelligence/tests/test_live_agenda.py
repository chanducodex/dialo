"""The agenda beside "Still to cover": from the invite (or the prep brief's suggested topics), ticked when the live
notes cover an item or by hand, with time left, a nudge past halfway and a five-minute warning."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import web_live_notes
from dialo_intel.account_prep import prep_brief
from dialo_intel.agenda import agenda_key
from dialo_intel.live_checklist import build_agenda, call_plan
from dialo_intel.live_notes import AgendaHit, LiveNotes, LiveNotesStore
from tests.fakes import ORIGIN, ROW, World

ADMIN = "admin@atlas.test"
FETCH = {**ORIGIN, "x-requested-with": "fetch"}
OWN = frozenset({"atlas.test"})
BODY = "Agenda:\\n1. Introductions\\n2. Pilot results\\n3. Pricing and next steps"


def ics(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def invite_row(started_min_ago=40, length_min=60, body=BODY, guests=("sam@acme-health.test",), **changes):
    start = datetime.now(timezone.utc) - timedelta(minutes=started_min_ago)
    props = {"DTSTART": [{"value": ics(start)}], "DTEND": [{"value": ics(start + timedelta(minutes=length_min))}]}
    if body is not None:
        props["DESCRIPTION"] = [{"value": body}]
    data = {"title": "Acme pilot review", "scheduled_at": start.isoformat(),
            "attendees": [{"email": g} for g in (*guests, ADMIN)],
            "calendar_sources": [{"id": "cal-1", "event": {"component": {"properties": props}}}]}
    return {**ROW, "status": "active", "end_time": None, "data": data, **changes}


# ---- the pure part ---------------------------------------------------------------------------------------------
def test_the_invite_agenda_wins_and_the_prep_brief_fills_in_without_one():
    row = invite_row()
    plan = call_plan(row, prep_brief(row, [], OWN))
    assert plan.source == "invite" and plan.items == ("Introductions", "Pilot results", "Pricing and next steps")
    bare = invite_row(body=None)
    suggested = call_plan(bare, prep_brief(bare, [], OWN))
    assert suggested.source == "suggested" and suggested.items[0].startswith("Introductions")
    internal = invite_row(body=None, guests=("kim@atlas.test",))
    assert call_plan(internal, prep_brief(internal, [], OWN)).items == ()
    assert plan.end - plan.start == timedelta(minutes=60)


def test_items_tick_from_the_notes_and_a_hand_mark_wins():
    row = invite_row(started_min_ago=10)
    plan = call_plan(row, prep_brief(row, [], OWN))
    keys = {item: "agenda-" + agenda_key(item) for item in plan.items}
    todo = build_agenda(plan, frozenset({keys["Introductions"], keys["Pilot results"]}),
                        {keys["Pilot results"]: "hidden", keys["Pricing and next steps"]: "ticked"},
                        datetime.now(timezone.utc))
    states = {t.label: t.state for t in todo.topics}
    assert states == {"Introductions": "auto", "Pilot results": "hidden", "Pricing and next steps": "ticked"}
    assert (todo.done, todo.total) == (2, 2) and todo.timing.phase == "on"


def test_past_halfway_the_nudge_names_only_open_items_and_the_end_warns():
    row = invite_row(started_min_ago=40)
    plan = call_plan(row, prep_brief(row, [], OWN))
    first = "agenda-" + agenda_key("Introductions")
    todo = build_agenda(plan, frozenset({first}), {}, datetime.now(timezone.utc))
    assert todo.timing.phase == "midway"
    assert todo.timing.nudge == "Past halfway. Still to cover: Pilot results and Pricing and next steps."
    late = build_agenda(plan, frozenset(), {}, plan.end - timedelta(minutes=3))
    assert late.timing.nudge == "3 min left: agree next steps and who does what."


# ---- on the page --------------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(web_live_notes, "GAPS_TTL_S", 0)
    w = World(tmp_path, rows=[invite_row()])
    w.client(ADMIN)
    w.notes = LiveNotesStore(w.settings.data_dir / "dialo.db")
    return w


def agenda_of(html: str) -> str:
    found = re.search(r'<div class="ln-agenda"[^>]*>.*?<!--/ln-agenda-->', html, re.S)
    assert found, "no agenda"
    return unescape(found.group(0))


def test_the_live_page_shows_the_agenda_beside_still_to_cover_with_time_left(world):
    html = world.client(ADMIN).get("/meetings/6").text
    live_part = re.search(r'data-live-region="live-notes"[^>]*>(.*?)<!--/live:live-notes-->', html, re.S).group(1)
    agenda = agenda_of(live_part)
    assert "From the calendar invite" in agenda and "0 of 3 covered" in agenda
    for item in ("Introductions", "Pilot results", "Pricing and next steps"):
        assert item in agenda
    assert re.search(r"(19|20|21) min left", agenda)
    assert "Past halfway. Still to cover: Introductions, Pilot results and Pricing and next steps." in agenda
    assert 'class="ln-cover"' in live_part and 'style="' not in agenda


def test_covering_an_item_in_the_notes_ticks_it(world):
    world.notes.turn_on(6, 1, 1)
    world.notes.save(6, LiveNotes(summary="s", agenda_covered=[AgendaHit(key=agenda_key("Pilot results"),
                                                                         quote="the pilot went well")]), 3)
    agenda = agenda_of(world.client(ADMIN).get("/meetings/6").text)
    key = agenda_key("Pilot results")
    assert re.search(r'ln-topic auto"[^>]*data-topic="agenda-%s"' % key, agenda) and "1 of 3 covered" in agenda
    assert "Still to cover: Introductions and Pricing and next steps." in agenda


def test_a_person_ticks_or_hides_an_item_in_place(world):
    browser = world.client(ADMIN)
    key = "agenda-" + agenda_key("Introductions")
    ticked = browser.post("/meetings/6/live-notes/checklist", data={"topic": key, "action": "tick"}, headers=FETCH)
    assert ticked.status_code == 200 and 'id="ln-agenda"' in ticked.text and "<html" not in ticked.text
    assert re.search(r'ln-topic ticked"[^>]*data-topic="%s"' % key, ticked.text) and "1 of 3 covered" in ticked.text
    hidden = browser.post("/meetings/6/live-notes/checklist", data={"topic": key, "action": "hide"}, headers=FETCH)
    assert "Hidden (1)" in hidden.text and "0 of 2 covered" in hidden.text
    assert browser.post("/meetings/6/live-notes/checklist", data={"topic": "agenda-0000000000", "action": "tick"},
                        headers=FETCH).status_code == 400


def test_without_an_invite_agenda_the_prep_brief_topics_are_the_agenda(tmp_path):
    w = World(tmp_path, rows=[invite_row(body=None, guests=("new@globex.test",))])
    agenda = agenda_of(w.client(ADMIN).get("/meetings/6").text)
    assert "Suggested from the prep brief" in agenda and "Introductions, and what they want from today" in agenda


def test_the_suggested_agenda_claude_ticks_is_the_one_the_recorder_sees(tmp_path, monkeypatch):
    """Without an invite agenda the notes tick the recording owner's prep topics: the same list, so the same keys,
    as the owner's own page shows (otherwise nothing would ever tick by itself)."""
    from tests.test_accounts_web import analysed, engine_row
    monkeypatch.setattr(web_live_notes, "GAPS_TTL_S", 0)
    rows = [invite_row(body=None), engine_row(7, "sam@acme-health.test", ADMIN, days_ago=5)]
    w = World(tmp_path, rows=rows)
    browser = w.client(ADMIN)
    w.service.store.remember_meetings(rows)
    w.service.store.save(analysed(7, days_ago=5, title="Acme discovery"))
    on_page = re.findall(r'data-topic="(agenda-[0-9a-f]+)"', agenda_of(browser.get("/meetings/6").text))
    owner = w.accounts.users.by_email(ADMIN)
    ticked_by_notes = web_live_notes.owner_agenda(w.service, w.accounts, w.settings)(owner.engine_user_id, rows[0])
    assert len(on_page) >= 3 and on_page == ["agenda-" + agenda_key(item) for item in ticked_by_notes]
    assert any(item.startswith("Recap the last meeting") for item in ticked_by_notes)      # from the history


def test_the_live_script_swaps_the_agenda_in_place_too():
    from pathlib import Path
    script = (Path(web_live_notes.__file__).parent / "static" / "live.js").read_text(encoding="utf-8")
    assert "ln-agenda" in script
