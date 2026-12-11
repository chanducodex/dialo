"""dialo.db: one connection helper (WAL, busy timeout), ordered schema changes recorded once, the indexes the
main pages sort by, writes only when a remembered meeting changed, reports from a newer Dialo still loading after a
rollback, and a locked database answering 503 with Retry-After instead of an error page."""
import json
import sqlite3
import threading
from datetime import datetime, timezone

import pytest

from dialo_intel import db
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.store import Store
from tests.fakes import World
from tests.test_analyze import SAMPLE

ADMIN = "admin@example.test"


def report(meeting_id: int, owner: int = 1) -> StoredAnalysis:
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id,
                                             owner_id=owner),
                          transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                          analyzed_at=datetime(2026, 12, 7, 11, tzinfo=timezone.utc))


def old_database(path):
    """A dialo.db as an early Dialo left it: no owner or AI title on analyses, no recorded schema changes."""
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE analyses (meeting_key TEXT PRIMARY KEY, analyzed_at TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE questions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, scope TEXT NOT NULL,
                                question TEXT NOT NULL, answer TEXT NOT NULL, asked_at TEXT NOT NULL);
        CREATE TABLE hubspot_syncs (id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_key TEXT NOT NULL, mode TEXT NOT NULL,
                                    deal_id TEXT, plan TEXT NOT NULL, results TEXT, created_at TEXT NOT NULL);
    """)
    old.execute("INSERT INTO analyses VALUES ('7', '2026-12-07T11:00:00+00:00', ?)", (report(7).model_dump_json(),))
    old.execute("INSERT INTO questions (user_id, scope, question, answer, asked_at) VALUES "
                "(1, 'meeting:7', 'Budget?', '{\"answer\": \"Fixed\"}', '2026-12-07')")
    old.commit()
    old.close()


def indexes(store: Store) -> set[str]:
    return {r[0] for r in store._db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


# ---- the connection -------------------------------------------------------------------------------------
def test_every_connection_uses_write_ahead_logging_and_waits_for_a_busy_database(tmp_path):
    conn = db.connect(tmp_path / "dialo.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1               # NORMAL
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    seen = []
    worker = threading.Thread(target=lambda: seen.append(conn.execute("SELECT 41 + 1").fetchone()[0]))
    worker.start()
    worker.join()
    assert seen == [42]                                                         # shareable between threads


def test_a_reader_is_not_blocked_by_an_open_write(tmp_path):
    writer, reader = db.connect(tmp_path / "dialo.db"), db.connect(tmp_path / "dialo.db")
    writer.execute("CREATE TABLE t (x)")
    writer.commit()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t VALUES (1)")
    assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 0          # WAL: no "database is locked"
    writer.commit()
    assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 1


def test_the_stores_open_dialo_db_through_the_helper(tmp_path):
    store = Store(tmp_path / "dialo.db")
    assert store._db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    world = World(tmp_path / "w")
    assert world.accounts.users._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# ---- schema changes --------------------------------------------------------------------------------------
def test_an_older_database_is_upgraded_once_with_its_data_kept(tmp_path):
    old_database(tmp_path / "dialo.db")
    store = Store(tmp_path / "dialo.db")
    assert store.added_owner_column
    assert db.columns(store._db, "analyses") >= {"owner_id", "ai_title"}
    assert {"analyses_by_time", "analyses_by_owner", "questions_by_scope", "hubspot_syncs_by_meeting"} <= indexes(store)
    assert db.applied_versions(store._db) == {m.version for m in db.MIGRATIONS}
    assert store.get(7).meeting.meeting_id == 7 and store.questions(1, "meeting:7")[0]["question"] == "Budget?"
    assert store.adopt_unowned(1) == 1 and store.owner_of(7) == 1
    again = Store(tmp_path / "dialo.db")
    assert not again.added_owner_column and db.migrate(again._db) == []        # recorded: never applied twice


def test_a_fresh_database_gets_every_change_and_records_them(tmp_path):
    store = Store(tmp_path / "dialo.db")
    rows = store._db.execute("SELECT version, description FROM schema_version ORDER BY version").fetchall()
    assert [v for v, _ in rows] == sorted(m.version for m in db.MIGRATIONS) and all(d for _, d in rows)


def test_a_change_waits_until_its_table_exists(tmp_path):
    conn = db.connect(tmp_path / "dialo.db")
    later = (db.Migration(1, "notes_later", "a column for a table made later",
                          db.add_column("notes_later", "colour", "TEXT")),)
    assert db.migrate(conn, later) == []
    conn.execute("CREATE TABLE notes_later (id INTEGER PRIMARY KEY)")
    assert db.migrate(conn, later) == [1] and "colour" in db.columns(conn, "notes_later")


def test_a_change_that_fails_is_rolled_back_and_tried_again_next_time(tmp_path):
    conn = db.connect(tmp_path / "dialo.db")
    conn.execute("CREATE TABLE things (id INTEGER PRIMARY KEY)")

    def half_then_fail(c):
        c.execute("ALTER TABLE things ADD COLUMN size INTEGER")
        raise RuntimeError("disk full")

    with pytest.raises(RuntimeError):
        db.migrate(conn, (db.Migration(1, "things", "size", half_then_fail),))
    assert "size" not in db.columns(conn, "things") and 1 not in db.applied_versions(conn)
    assert db.migrate(conn, (db.Migration(1, "things", "size", db.add_column("things", "size", "INTEGER")),)) == [1]


def test_the_main_lookups_use_their_indexes(tmp_path):
    store = Store(tmp_path / "dialo.db")

    def plan(sql: str, params=()) -> str:
        return " ".join(str(r[-1]) for r in store._db.execute("EXPLAIN QUERY PLAN " + sql, params))

    assert "questions_by_scope" in plan("SELECT question FROM questions WHERE user_id = ? AND scope = ? "
                                        "ORDER BY id DESC LIMIT 5", (1, "meeting:7"))
    assert "hubspot_syncs_by_meeting" in plan("SELECT mode FROM hubspot_syncs WHERE meeting_key = ? "
                                              "ORDER BY id DESC LIMIT 1", ("7",))
    assert "analyses_by_owner" in plan("SELECT payload FROM analyses WHERE owner_id = ? ORDER BY analyzed_at DESC", (1,))
    assert "analyses_by_time" in plan("SELECT payload FROM analyses ORDER BY analyzed_at DESC")


# ---- what the store writes and reads ----------------------------------------------------------------------
def test_remembering_meetings_writes_only_the_rows_that_changed(tmp_path):
    store = Store(tmp_path / "dialo.db")
    rows = [{"id": i, "user_id": 1, "platform": "teams", "native_meeting_id": str(i), "status": "completed"}
            for i in range(1, 51)]
    store.remember_meetings(rows)
    before = store._db.total_changes
    store.remember_meetings(rows)
    assert store._db.total_changes == before                                    # nothing changed: nothing written
    store.remember_meetings([{**rows[0], "status": "failed"}, *rows[1:]])
    assert store._db.total_changes == before + 1
    assert store.meeting_rows([1])[1]["status"] == "failed" and store.meeting_owner(1) == 1


def test_a_report_written_by_a_newer_dialo_still_loads_after_a_rollback(tmp_path):
    store = Store(tmp_path / "dialo.db")
    newer = json.loads(report(9).model_dump_json())
    newer["analysis"]["deal_stage_guess"] = "proposal"                          # fields this version doesn't know
    newer["meeting"]["calendar_id"] = "cal-1"
    newer["reviewed_by"] = "sam@example.test"
    with store._db:
        store._db.execute("INSERT INTO analyses (meeting_key, analyzed_at, payload, owner_id) VALUES ('9', ?, ?, 1)",
                          ("2026-12-07T11:00:00+00:00", json.dumps(newer)))
    loaded = store.get(9)
    assert loaded is not None and loaded.analysis.summary == report(9).analysis.summary
    assert [s.meeting.meeting_id for s in store.all(owner_id=1)] == [9]
    broken = {**newer, "analysis": {"summary": 5}}                              # really broken: still skipped
    with store._db:
        store._db.execute("UPDATE analyses SET payload = ? WHERE meeting_key = '9'", (json.dumps(broken),))
    assert store.get(9) is None


def test_analysis_times_are_read_without_loading_the_reports(tmp_path):
    store = Store(tmp_path / "dialo.db")
    store.save(report(7))
    assert store.analyzed_times([7, 8]) == {"7": datetime(2026, 12, 7, 11, tzinfo=timezone.utc)}


# ---- a locked database ------------------------------------------------------------------------------------
def test_a_locked_database_answers_503_with_retry_after(tmp_path):
    world = World(tmp_path)
    client = world.client(ADMIN)

    @world.app.get("/locked-for-test")
    def locked():
        raise sqlite3.OperationalError("database is locked")

    reply = client.get("/locked-for-test")
    assert reply.status_code == 503 and reply.headers["retry-after"] == "5"
    assert "busy" in reply.text.lower() and "database is locked" not in reply.text


def test_other_database_errors_are_not_disguised_as_busy(tmp_path):
    world = World(tmp_path)
    client = world.client(ADMIN)

    @world.app.get("/broken-for-test")
    def broken():
        raise sqlite3.OperationalError("no such table: nothing")

    with pytest.raises(sqlite3.OperationalError):
        client.get("/broken-for-test")


def test_every_store_opens_dialo_db_through_the_helper():
    """Write-ahead logging and the busy timeout only help if every connection has them."""
    from pathlib import Path

    import dialo_intel
    probes = {"db.py", "web_ready.py"}              # the helper itself; the readiness probe's short read-only check
    source = Path(dialo_intel.__file__).parent
    direct = [p.name for p in source.glob("*.py") if p.name not in probes and "sqlite3.connect(" in p.read_text("utf-8")]
    assert direct == []
