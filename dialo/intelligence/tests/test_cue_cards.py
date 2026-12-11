"""Live cue cards: while the transcript streams, a line naming a tracked topic sends the rep its card once (not again
within a minute), only on the rep's own live page and never on a shared or public page."""
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from html import unescape

import pytest

from dialo_intel.cue_cards import CueCards
from dialo_intel.live_feed import segment as live_segment
from dialo_intel.tracker_defs import clean_tracker
from dialo_intel.trackers_store import TrackerStore
from dialo_intel.web_live_feed import live_feed_router
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ROW, World
from tests.test_live_feed import FakeSocket, frame

ADMIN, BOSS = "admin@example.test", "boss@example.test"
LIVE = dict(ROW, status="active", end_time=None)
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
CARD = {"name": "Rival Co", "category": "competitor", "phrases": "Rival Co", "enabled": "on",
        "points": "We integrate natively\nNo per-seat fees", "proof": "Northwind cut onboarding to 2 days",
        "links": "Battlecard | /workspace/battlecards"}


def raw(text, start_s, completed=True):
    """An engine segment, as it arrives on the live feed."""
    return {"segment_id": f"s{start_s}", "speaker": "Ana", "text": text, "start": start_s, "completed": completed}


def segment(text, start_s, completed=True):
    """The same segment as the stream relays it to the page."""
    return live_segment(raw(text, start_s, completed))


@pytest.fixture
def store(tmp_path):
    return TrackerStore(tmp_path / "t.db")


# ---- matching streamed lines --------------------------------------------------------------------------------------
def test_a_streamed_line_naming_a_competitor_gives_one_cue_with_its_card(store):
    rival = store.save(clean_tracker(CARD), "a@x.test")
    watch = CueCards(store).watch(6, user_id=3)
    [cue] = watch.cues([segment("We looked at Rival Co last year", 75)], now=NOW)
    assert cue["tracker"] == rival.id and cue["name"] == "Rival Co" and cue["at_ms"] == 75_000
    assert cue["points"] == ["We integrate natively", "No per-seat fees"]
    assert cue["links"] == [{"label": "Battlecard", "href": "/workspace/battlecards"}]
    assert store.last_cues(6, 3) == {rival.id: 75_000}                     # the log of cards shown


def test_repeated_mentions_within_a_minute_do_not_spam(store):
    store.save(clean_tracker(CARD), "a@x.test")
    watch = CueCards(store).watch(6, user_id=3)
    assert len(watch.cues([segment("Rival Co", 10), segment("Rival Co again", 30)], now=NOW)) == 1
    assert watch.cues([segment("still Rival Co", 65)], now=NOW) == []
    assert len(watch.cues([segment("Rival Co once more", 71)], now=NOW)) == 1
    again = CueCards(store).watch(6, user_id=3)                            # a reconnect resends recent lines
    assert again.cues([segment("Rival Co once more", 71)], now=NOW) == []


def test_drafts_trackers_without_a_card_and_switched_off_trackers_give_no_cue(store):
    store.save(clean_tracker({**CARD, "points": "", "proof": "", "links": ""}), "a@x.test")
    watch = CueCards(store).watch(6, user_id=3)
    assert watch.cues([segment("Rival Co", 10)], now=NOW) == []
    store.save(clean_tracker({**CARD, "name": "Pricing", "phrases": "discount", "enabled": ""}), "a@x.test")
    store.save(clean_tracker({**CARD, "name": "Security", "phrases": "SOC 2"}), "a@x.test")
    watch = CueCards(store).watch(6, user_id=3)
    assert watch.cues([segment("a discount", 20), segment("SOC 2 report", 30, completed=False)], now=NOW) == []


# ---- the live stream ------------------------------------------------------------------------------------------------
def wire(world, socket):
    @asynccontextmanager
    async def connect(url, **kwargs):
        yield socket

    world.use_router(live_feed_router(MeetingAccess(world.service, world.accounts), connect=connect))


@pytest.fixture
def live_world(tmp_path):
    w = World(tmp_path, rows=[LIVE])
    w.client(ADMIN)                                                        # the admin's notetaker is in meeting 6
    w.service.store.remember_meetings([LIVE])
    TrackerStore(w.settings.data_dir / "dialo.db").save(clean_tracker(CARD), ADMIN)
    return w


def transcript_frames(*segments):
    return [frame(type="transcript", meeting={"id": 6}, segments=[s]) for s in segments] + [
        frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"})]


def cue_events(body: str) -> list[dict]:
    return [json.loads(data) for data in re.findall(r"event: cue\ndata: (.*)\n", body)]


def test_the_rep_gets_one_cue_event_for_a_competitor_named_on_the_call(live_world):
    wire(live_world, FakeSocket(transcript_frames(raw("We use Rival Co today", 90), raw("Rival Co is fine", 110))))
    body = live_world.client(ADMIN).get("/meetings/6/live/stream?after=999000").text
    [cue] = cue_events(body)
    assert cue["name"] == "Rival Co" and "No per-seat fees" in cue["points"]
    assert body.index("We use Rival Co today") < body.index("event: cue")


def test_a_colleague_watching_the_call_gets_the_transcript_but_no_cards(live_world):
    live_world.add_person(BOSS, "manager")
    wire(live_world, FakeSocket(transcript_frames(raw("We use Rival Co today", 90))))
    body = live_world.client(BOSS).get("/meetings/6/live/stream?after=999000").text
    assert "We use Rival Co today" in body and "event: cue" not in body


def test_cards_show_on_the_reps_live_page_only(live_world):
    from tests.test_public_view import make_link
    admin = live_world.client(ADMIN)
    page = admin.get("/meetings/6").text
    assert "data-cue-cards" in page and "/static/cue-cards.js" in page
    live_world.add_person(BOSS, "manager")
    assert "data-cue-cards" not in live_world.client(BOSS).get("/meetings/6").text
    token = make_link(admin)
    public = live_world.client().get(f"/s/{token}")
    text = unescape(public.text)
    assert public.status_code == 200
    assert "data-cue-cards" not in text and "cue-cards.js" not in text and "We integrate natively" not in text
    assert "live/stream" not in text
