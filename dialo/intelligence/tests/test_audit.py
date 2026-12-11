"""The audit log: who opened, played, exported, shared and deleted what, and every admin change, on its own admin page
with filters and a CSV export. Rows hold ids and action names only, never a meeting's title or anything said in it,
and are kept for at least a year."""
import csv
import io
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel import audit_log
from dialo_intel.users import UserStore
from tests.fakes import ORIGIN, ROW, World
from tests.test_public_view import make_link

ADMIN, SAM = "admin@example.test", "sam@example.test"
TITLE = "Initech renewal call"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.operator_engine.rows = [{**ROW, "data": {"title": TITLE}}]
    w.service.analyze(w.operator_engine, 6)
    return w


def rows(world, action):
    return [a for a in world.accounts.users.search_audit(action=action)]


# ---- each action writes one row ---------------------------------------------------------------------------------
def test_viewing_a_meeting_writes_one_row_however_often_the_page_reloads(world):
    admin = world.client(ADMIN)
    for _ in range(3):
        assert admin.get("/meetings/6").status_code == 200
    found = rows(world, audit_log.VIEWED_MEETING)
    assert len(found) == 1 and found[0]["meeting_id"] == 6 and found[0]["actor"] == ADMIN
    assert found[0]["actor_id"] == world.accounts.users.by_email(ADMIN).id


def test_streaming_and_downloading_the_recording_are_each_one_row(world):
    admin = world.client(ADMIN)
    for _ in range(4):                                       # a player asks for the recording again and again
        admin.get("/meetings/6/recording", headers={"range": "bytes=0-"})
    admin.get("/meetings/6/recording?download=true")
    assert len(rows(world, audit_log.STREAMED_RECORDING)) == 1
    assert [r["meeting_id"] for r in rows(world, audit_log.DOWNLOADED_RECORDING)] == [6]


def test_exporting_a_transcript_writes_a_row_per_download_with_its_format(world):
    admin = world.client(ADMIN)
    admin.get("/meetings/6/transcript.txt")
    admin.get("/meetings/6/transcript.srt")
    assert sorted(r["detail"] for r in rows(world, audit_log.EXPORTED_TRANSCRIPT)) == ["srt", "txt"]


def test_a_share_link_created_and_opened_are_both_recorded(world):
    admin = world.client(ADMIN)
    token = make_link(admin)
    created = rows(world, "created a share link")
    assert len(created) == 1 and created[0]["meeting_id"] == 6
    visitor = world.client()
    visitor.get(f"/s/{token}")
    visitor.get(f"/s/{token}")
    opened = rows(world, audit_log.OPENED_SHARE_LINK)
    assert len(opened) == 1 and opened[0]["meeting_id"] == 6 and opened[0]["target"].startswith("link ")
    assert opened[0]["actor"] == audit_log.LINK_VISITOR and token not in str(opened)


def test_deleting_a_meeting_is_recorded_without_its_title(world):
    admin = world.client(ADMIN)
    admin.get("/meetings/6")
    admin.post("/meetings/6/delete", data={"confirm": "delete"}, headers=ORIGIN)
    deleted = rows(world, "deleted meeting")
    assert len(deleted) == 1 and deleted[0]["meeting_id"] == 6
    assert TITLE not in repr(world.accounts.users.search_audit(limit=500))


def test_admin_setting_changes_are_on_record(world):
    admin = world.client(ADMIN)
    admin.post("/settings/ai", data={"purpose": "ask", "model": "haiku", "timeout_s": "60"}, headers=ORIGIN)
    assert [r["target"] for r in rows(world, "changed the AI model")] == ["ask"]
    world.service.hubspot_setup = lambda: [{"ok": True}, {"ok": True}]
    admin.post("/hubspot/setup", headers=ORIGIN)
    assert [r["detail"] for r in rows(world, "set up the HubSpot fields")] == ["2 of 2 fields"]


def test_a_shared_links_transcript_and_recording_are_on_record(world):
    token = make_link(world.client(ADMIN), allow_download="on")
    visitor = world.client()
    visitor.get(f"/s/{token}")
    visitor.get(f"/s/{token}/transcript.txt")
    visitor.get(f"/s/{token}/recording", headers={"range": "bytes=0-"})
    visitor.get(f"/s/{token}/recording?download=1")
    for action in (audit_log.DOWNLOADED_SHARED_TRANSCRIPT, audit_log.STREAMED_SHARED_RECORDING,
                   audit_log.DOWNLOADED_SHARED_RECORDING):
        found = rows(world, action)
        assert len(found) == 1 and found[0]["meeting_id"] == 6 and found[0]["actor"] == audit_log.LINK_VISITOR, action
        assert found[0]["target"].startswith("link ") and token not in str(found[0])


def listed(html: str) -> str:
    """The rows of the audit page's table ('' when nothing is listed), without the filter form's choices."""
    return html.split("data-audit-rows", 1)[1] if "data-audit-rows" in html else ""


# ---- the page and the export ------------------------------------------------------------------------------------
def test_members_get_403_for_the_page_and_the_export(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    assert sam.get("/admin/audit").status_code == 403 and sam.get("/admin/audit.csv").status_code == 403


def test_the_page_filters_by_person_action_meeting_and_date(world):
    admin = world.client(ADMIN)
    admin.get("/meetings/6")
    world.client(SAM)
    users = world.accounts.users
    users.log("sam@example.test", "shared a meeting", "meeting 9", "with admin@example.test")
    page = admin.get("/admin/audit").text
    assert "Audit log" in page and "viewed a meeting" in listed(page) and "shared a meeting" in listed(page)
    by_action = listed(admin.get("/admin/audit", params={"action": "viewed a meeting"}).text)
    assert "viewed a meeting" in by_action and "with admin@example.test" not in by_action
    by_meeting = listed(admin.get("/admin/audit", params={"meeting": "9"}).text)
    assert "with admin@example.test" in by_meeting and "viewed a meeting" not in by_meeting
    by_person = listed(admin.get("/admin/audit", params={"person": SAM}).text)
    assert "with admin@example.test" in by_person and "viewed a meeting" not in by_person
    later = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()
    assert listed(admin.get("/admin/audit", params={"start": later}).text) == ""
    assert "Nothing matches" in admin.get("/admin/audit", params={"start": later}).text


def test_the_csv_export_respects_the_filters(world):
    admin = world.client(ADMIN)
    admin.get("/meetings/6")
    admin.get("/meetings/6/transcript.txt")
    response = admin.get("/admin/audit.csv", params={"action": audit_log.EXPORTED_TRANSCRIPT})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    table = list(csv.reader(io.StringIO(response.text)))
    assert table[0] == ["When (UTC)", "Who", "Action", "Meeting", "Whom or what", "Detail"]
    assert [row[2] for row in table[1:]] == [audit_log.EXPORTED_TRANSCRIPT] and table[1][3] == "6"


def test_exporting_the_audit_log_is_itself_on_record_with_its_filters(world):
    admin = world.client(ADMIN)
    admin.get("/meetings/6/transcript.txt")
    admin.get("/admin/audit.csv", params={"action": audit_log.EXPORTED_TRANSCRIPT, "meeting": "6"})
    exported = rows(world, audit_log.EXPORTED_AUDIT_LOG)
    assert len(exported) == 1 and exported[0]["actor"] == ADMIN and exported[0]["meeting_id"] is None
    assert exported[0]["detail"] == f"1 row, action {audit_log.EXPORTED_TRANSCRIPT}, meeting 6"


def test_csv_cells_can_not_become_spreadsheet_formulas():
    text = audit_log.to_csv([{"at": "2026-12-09T10:00:00+00:00", "actor": "=HYPERLINK(\"x\")", "action": "+1",
                              "meeting_id": None, "target": "-2", "detail": "@sum"}])
    row = list(csv.reader(io.StringIO(text)))[1]
    assert [cell[0] for cell in row[1:3]] == ["'", "'"] and row[4].startswith("'") and row[5].startswith("'")


# ---- what is kept, and for how long -------------------------------------------------------------------------------
def test_audit_rows_can_not_be_changed_or_deleted_inside_a_year(tmp_path):
    users = UserStore(tmp_path / "d.db")
    users.log(ADMIN, "changed role", SAM, "member -> admin")
    with sqlite3.connect(tmp_path / "d.db") as db:
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("UPDATE audit SET detail = 'nothing happened'")
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("DELETE FROM audit")
    assert users.audit()[0]["detail"] == "member -> admin"


def an_old_row(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(days=audit_log.KEEP_DAYS + 5)).isoformat()
    with sqlite3.connect(tmp_path / "d.db") as db:
        db.execute("INSERT INTO audit (at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
                   (old, ADMIN, "changed role", SAM, ""))


def test_rows_older_than_the_keep_period_are_pruned_and_the_run_is_recorded(tmp_path):
    users = UserStore(tmp_path / "d.db")
    an_old_row(tmp_path)
    assert users.prune_audit() == 1 and users.prune_audit() == 0
    assert [a["action"] for a in users.audit(10)] == [audit_log.RETENTION_RUN]
    assert audit_log.KEEP_DAYS >= 366


def test_the_first_row_of_the_day_prunes_the_log(tmp_path):
    users = UserStore(tmp_path / "d.db")
    an_old_row(tmp_path)
    users.log(ADMIN, "added user", SAM)
    assert [a["action"] for a in users.audit(10)] == [audit_log.RETENTION_RUN, "added user"]


def test_a_prune_that_fails_never_stops_the_row_being_written(tmp_path, monkeypatch):
    users = UserStore(tmp_path / "d.db")

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(audit_log, "prune", broken)
    users.log(ADMIN, "signed in", ADMIN)                         # a sign-in goes on
    assert [a["action"] for a in users.audit(10)] == ["signed in"]


def test_an_older_log_gains_meeting_ids_and_loses_meeting_titles(tmp_path):
    with sqlite3.connect(tmp_path / "d.db") as db:                   # the audit table as it was before
        db.execute("CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT NOT NULL, "
                   "action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')")
        db.execute("INSERT INTO audit (at, actor, action, target, detail) VALUES "
                   "('2026-12-01T10:00:00+00:00', ?, 'deleted meeting', '6', ?), "
                   "('2026-12-01T11:00:00+00:00', ?, 'shared a meeting', 'meeting 7', 'with sam@example.test')",
                   (ADMIN, TITLE, ADMIN))
    found = {a["action"]: a for a in UserStore(tmp_path / "d.db").search_audit()}
    assert found["deleted meeting"]["meeting_id"] == 6 and found["deleted meeting"]["detail"] == ""
    assert found["shared a meeting"]["meeting_id"] == 7
