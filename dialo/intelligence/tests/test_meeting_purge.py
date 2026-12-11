"""Deleting a meeting removes it from every Dialo store: a meeting seeded into each store that keeps anything about
meetings leaves no row with its id and no copy of its title anywhere in Dialo's databases."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.accounts_view import MeetingFact, action_key
from dialo_intel.chat_store import ChatStore
from dialo_intel.comments_store import CommentStore
from dialo_intel.consent import ConsentStore
from dialo_intel.context_store import ContextStore
from dialo_intel.email_log import EmailLog
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.live_notes import LiveNotesStore
from dialo_intel.notes_store import NotesStore
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.plan_store import PlanStore
from dialo_intel.private_store import PrivateStore
from dialo_intel.recording_plan import Decision, Planned
from dialo_intel.retention import RetentionStore
from dialo_intel.share_store import LinkOptions, ShareStore
from dialo_intel.speakers_store import Person, SpeakersStore
from dialo_intel.stats_store import StatsStore
from dialo_intel.week_story import Story
from dialo_intel.week_story_store import WeekStoryStore
from tests.fakes import ORIGIN, ROW, World

ADMIN = "admin@example.test"
TITLE = "Initech renewal call"
KEPT = "Globex pricing review"
NOW = datetime.now(timezone.utc)
ID_COLUMNS = ("meeting_id", "meeting_key", "row_id")
BY_DESIGN = {"audit",             # the audit log keeps the meeting's id (never its title), by design
             "consent_notices", "consent_objections"}     # what each guest was told and asked: kept as a record


def seed(world) -> None:
    """Something about meeting 6 in every store that keeps meetings, and an unrelated chat that must stay."""
    data, admin = world.settings.data_dir / "dialo.db", world.accounts.users.by_email(ADMIN)
    stored = world.service.store.get(6)
    world.service.store.save_question(admin.id, "meeting:6", f"What did {TITLE} decide?", {"answer": TITLE})
    world.service.store.log_sync(6, "preview", "deal-1", {"title": TITLE}, None)
    comment = CommentStore(data).add(6, admin.id, f"Comment on {TITLE}")
    NotificationStore(data).add(admin.id, "analysis", f"{TITLE} is ready", meeting_id=6)
    NotesStore(data).save(6, admin.id, f"My note on {TITLE}")
    ShareStore(data).grant(6, user_id=admin.id, owner_id=1, granted_by=admin.id, now=NOW)
    ShareStore(data).create_link(6, owner_id=1, created_by=admin.id, now=NOW,
                                 options=LinkOptions(days=7, password="", show_recording=False, allow_download=False,
                                                     restrict_to=(), clip_start=None, clip_end=None))
    PrivateStore(data).set_private(6, private=True, owner_engine_id=1, by_user_id=admin.id)
    LiveNotesStore(data).turn_on(6, admin.id, 1)
    SpeakersStore(data).set_name(6, "Speaker 1", Person("Dana"), by_user_id=admin.id, link=None)
    ContextStore(data).choose_type(6, "discovery", ADMIN)
    chats = ChatStore(data)
    about = chats.create(admin.id, f"About {TITLE}", {"meeting": 6})
    chats.add_message(admin.id, about.id, "user", f"Summarise {TITLE}")
    other = chats.create(admin.id, "Pipeline", {})
    chats.add_message(admin.id, other.id, "user", "Which deals moved?")
    chats.add_message(admin.id, other.id, "assistant", f"{TITLE} moved forward.", links={"1": 6})
    chats.add_message(admin.id, other.id, "assistant", f"{KEPT} stalled.", links={"1": 7})
    log = EmailLog(data)
    log.reserve("recap:6", "recap", [ADMIN], f"Meeting Notes for {TITLE}", "automatic")
    log.finish("recap:6", True)
    for key, subject in ((f"lobby:6:{admin.id}", f"Your notetaker is waiting to be let in: {TITLE}"),
                         (f"test:recap:6:{admin.id}:1", f"Meeting Notes for {TITLE}"),          # an admin's test send
                         (f"mention:{comment.id}:{admin.id}", f"Kim mentioned you on {TITLE}")):
        log.reserve(key, "notetaker", [ADMIN], subject, "automatic")
    WeekStoryStore(data).put(admin.id, "mine", "2026-W50", "fp", Story((f"{TITLE} went well.",), "ai"), NOW)
    item = stored.analysis.action_items[0]
    FollowUpStore(data).set_done(action_key(MeetingFact(stored=stored, row=None), item), admin.id, True)
    planned = Planned(row_id=6, user_id=admin.id, platform="teams", native_id="2908", at=NOW - timedelta(days=1),
                      attendees=(), armed=False, pinned=False, title=TITLE)
    PlanStore(data).save([Decision(6, admin.id, False, "Not recording", None)], {6: planned}, NOW)
    PlanStore(data).set_switch(admin.id, 6, NOW - timedelta(days=1), False)
    RetentionStore(data).mark_done(6, "recordings", NOW)
    consent = ConsentStore.at(world.settings.data_dir)
    told = consent.disclose(row_id=6, owner_id=admin.id, platform="teams", native_id="2908",
                            at=NOW - timedelta(days=1), email="dana@northwind.test")
    consent.record_objection(told, "recorded", NOW)


def leftovers(path) -> list[str]:
    """Every table row that still names meeting 6 or holds its title."""
    found = []
    with sqlite3.connect(path) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for table in tables:
            if table in BY_DESIGN or table.startswith("sqlite_"):
                continue
            columns = [r[1] for r in db.execute(f"PRAGMA table_info('{table}')")]
            for row in db.execute(f"SELECT * FROM '{table}'"):
                cells = dict(zip(columns, row))
                named = any(str(cells.get(c)) == "6" for c in ID_COLUMNS if c in cells)
                quoted = any(isinstance(v, str) and TITLE.lower() in v.lower() for v in cells.values())
                if named or quoted:
                    found.append(f"{table}: {cells}")
    return found


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.operator_engine.rows = [{**ROW, "data": {"title": TITLE}}]
    w.client(ADMIN)
    w.service.analyze(w.operator_engine, 6)
    w.service.store.remember_meetings(w.operator_engine.rows)
    return w


def test_deleting_a_meeting_leaves_nothing_of_it_in_any_store(world, tmp_path):
    seed(world)
    data = world.settings.data_dir / "dialo.db"
    assert leftovers(data) and leftovers(tmp_path / "d.db")             # the seeding reached both databases
    done = world.client(ADMIN).post("/meetings/6/delete", data={"confirm": "delete"}, headers=ORIGIN)
    assert "are deleted" in done.text and "couldn't be cleared" not in done.text
    assert leftovers(data) == [] and leftovers(tmp_path / "d.db") == []
    admin, chats = world.accounts.users.by_email(ADMIN), ChatStore(data)
    kept = [m.content for c in chats.chats(admin.id) for m in chats.messages(admin.id, c.id)]
    assert "Which deals moved?" in kept and f"{KEPT} stalled." in kept
    assert EmailLog(data).send_state("recap:6")["status"] == "sent"     # the send claim stays: it is never resent
