"""Search inside transcripts: your own meetings, plus colleagues' meetings you may read, never anything else."""
from datetime import datetime, timezone
from html import unescape

import pytest

from dialo_intel.meeting_search import group_hits, highlight, query_terms
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meeting_extras import meeting_extras_router
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"


def hit(meeting_id, text, start=12.5, speaker="Sam"):
    return {"meeting_db_id": meeting_id, "platform": "teams", "native_meeting_id": "2908", "start": start,
            "end": start + 4, "speaker": speaker, "text": text, "snippet": "<mark>ignored</mark>", "rank": 0.5}


# ---- the pure parts --------------------------------------------------------------------------------
@pytest.mark.parametrize("query, terms", [
    ("CAQH backlog", ("caqh", "backlog")),
    ('"credentialing delays" or roster -pricing', ("credentialing delays", "roster")),
    ("  a ", ()),
    ('""', ()),
])
def test_query_terms_follow_the_engines_search_syntax(query, terms):
    assert query_terms(query) == terms


def test_highlight_escapes_first_and_marks_every_term():
    html = str(highlight("Our <b>CAQH</b> backlog & caqh again", ("caqh", "backlog")))
    assert "<b>" not in html and "&lt;b&gt;" in html and "&amp;" in html
    assert html.count("<mark>") == 3 and "<mark>backlog</mark>" in html


def test_highlight_cuts_a_window_around_the_first_match():
    text = "x " * 300 + "the renewal date is March" + " y" * 300
    html = str(highlight(text, ("renewal",), width=80))
    assert html.startswith("…") and html.endswith("…") and "<mark>renewal</mark>" in html and len(unescape(html)) < 120


def test_hits_group_by_meeting_in_rank_order_with_a_few_lines_each():
    rows = {6: dict(ROW, data={"title": "Acme call"}), 7: dict(ROW, id=7, data={"title": "Globex"})}
    groups = group_hits([hit(7, "backlog one"), hit(6, "backlog two", 65), hit(7, "backlog three"), hit(7, "backlog four"),
                         hit(7, "backlog five"), hit(9, "backlog unknown")], rows, ("backlog",), lambda row: "", per_meeting=3)
    assert [g.meeting_id for g in groups] == [7, 6]
    assert len(groups[0].hits) == 3 and groups[1].hits[0].clock == "1:05" and groups[1].hits[0].seconds == 65
    assert groups[1].title == "Acme call"


# ---- the page ----------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.use_router(meeting_extras_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                       MeetingAccess(w.service, w.accounts)))
    return w


def test_searching_your_own_transcripts_links_to_the_moment(world):
    world.operator_engine.hits = [hit(6, "Our CAQH backlog is hurting us", start=73.2)]
    page = world.client(ADMIN).get("/search", params={"q": "caqh"})
    assert page.status_code == 200
    assert "/meetings/6?t=73#transcript" in page.text and "<mark>CAQH</mark>" in page.text and "1:13" in page.text


def test_colleagues_meetings_are_searched_only_when_you_may_read_them(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    sam_engine = world.engine_of(SAM)
    world.operator_engine.hits = [hit(6, "secret pricing discussion")]
    assert "<mark>pricing</mark>" not in sam.get("/search", params={"q": "pricing"}).text
    # once the admin shares meeting 6 with Sam, Sam's search covers it, through the owner's key and that one meeting
    access = MeetingAccess(world.service, world.accounts)
    world.service.store.remember_meetings([ROW])
    access.grants.grant(6, user_id=world.accounts.users.by_email(SAM).id, owner_id=1,
                        granted_by=world.accounts.users.by_email(ADMIN).id, now=datetime.now(timezone.utc))
    page = sam.get("/search", params={"q": "pricing"}).text
    assert "<mark>pricing</mark>" in page and "Recorded by" in page
    assert ("pricing", 6) in world.operator_engine.searches and set(sam_engine.searches) == {("pricing", None)}


def test_an_empty_or_failed_search_says_so(world):
    browser = world.client(ADMIN)
    assert "Type words" in browser.get("/search").text
    world.operator_engine.down = True
    assert "Cannot reach" in unescape(browser.get("/search", params={"q": "x"}).text)


def test_the_meetings_page_offers_transcript_search(world):
    assert 'href="/search"' in world.client(ADMIN).get("/").text                    # one search box; this link is the way in
    assert 'href="/search?q=pricing"' in world.client(ADMIN).get("/", params={"q": "pricing"}).text
