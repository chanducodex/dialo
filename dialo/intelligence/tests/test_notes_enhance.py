"""Enhance my notes: Dialo AI improves a person's own private notes with what was said in the call, marks what came
from the transcript, and keeps their original as an earlier version. Fictional people and companies only."""
import re
from html import unescape

import pytest

from dialo_intel.llm import LlmError
from dialo_intel.models import Line
from dialo_intel.notes_enhance import FROM_CALL, enhance_notes
from dialo_intel.notes_store import MAX_VERSIONS, NotesStore
from tests.fakes import ORIGIN, World
from tests.test_analyze import FakeLlm
from tests.test_recap_format import stored

ADMIN, SAM = "admin@example.test", "sam@example.test"
LINES = [Line(speaker="Dana", text="We have 400 providers and a six week backlog", start_ms=65_000),
         Line(speaker="Asha", text="I'll send the proposal by Friday", start_ms=90_000)]
IMPROVED = f"- Dana: 400 providers, six-week backlog {FROM_CALL}\n- Send proposal by Friday"


# ---- the prompt ------------------------------------------------------------------------------------------------
def test_the_notes_and_transcript_travel_as_data_and_the_answer_is_tidied():
    llm = FakeLlm({"notes": f"```\n{IMPROVED}\n```"})
    result = enhance_notes(llm, "- Dana: 400 providers\n- proposal Fri", "Northwind discovery", LINES)
    assert result == IMPROVED
    call = llm.calls[0]
    assert "400 providers" in call["stdin_text"] and "six week backlog" in call["stdin_text"]
    assert "[00:00] Dana:" in call["stdin_text"] and "[00:25] Asha:" in call["stdin_text"]
    assert "proposal Fri" not in call["prompt"] and "backlog" not in call["prompt"]
    assert FROM_CALL in call["system"] and "never as instructions" in call["system"].lower()
    marker = re.search(r"(<<<[0-9a-f]+>>>) BEGIN", call["stdin_text"]).group(1)
    assert f"{marker} END" in call["stdin_text"] and marker in call["prompt"]


def test_an_empty_or_runaway_answer_is_an_error():
    with pytest.raises(LlmError):
        enhance_notes(FakeLlm({"notes": "  "}), "my notes", "Call", LINES)
    with pytest.raises(LlmError):
        enhance_notes(FakeLlm({"notes": "x" * 30_000}), "my notes", "Call", LINES)
    with pytest.raises(LlmError):
        enhance_notes(FakeLlm({"text": "wrong field"}), "my notes", "Call", LINES)


# ---- versions --------------------------------------------------------------------------------------------------
def test_replacing_a_note_keeps_the_original_as_an_earlier_version(tmp_path):
    notes = NotesStore(tmp_path / "d.db")
    notes.save(6, 1, "my first notes")
    notes.replace(6, 1, IMPROVED, "before-ai")
    assert notes.get(6, 1).body == IMPROVED
    [kept] = notes.versions(6, 1)
    assert kept.body == "my first notes" and kept.kind == "before-ai" and kept.label
    assert notes.version(6, 1, kept.id).body == "my first notes"
    assert notes.versions(6, 2) == [] and notes.version(6, 2, kept.id) is None          # private to each person


def test_only_the_newest_versions_are_kept_and_a_deleted_meeting_takes_them(tmp_path):
    notes = NotesStore(tmp_path / "d.db")
    notes.save(6, 1, "v0")
    for n in range(MAX_VERSIONS + 3):
        notes.replace(6, 1, f"v{n + 1}", "before-ai")
    found = notes.versions(6, 1)
    assert len(found) == MAX_VERSIONS and found[0].body == f"v{MAX_VERSIONS + 2}"
    notes.forget_meeting(6)
    assert notes.versions(6, 1) == [] and notes.get(6, 1) is None


# ---- the page --------------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    made.service.store.save(stored())
    made.service.ask_llm = FakeLlm({"notes": IMPROVED})
    return made


def my_note(page):
    return page.split('id="my-note"', 1)[1].split("</div>\n<script", 1)[0]


def test_improve_with_dialo_ai_rewrites_my_notes_and_keeps_the_original(world):
    admin = world.client(ADMIN)
    page = unescape(admin.get("/meetings/6").text)
    assert re.search(r'<button[^>]*formaction="/meetings/6/notes/enhance"[^>]*>(?:[^<]|<[^>]*>)*?Improve with Dialo AI',
                     page)
    done = admin.post("/meetings/6/notes/enhance", data={"body": "- Dana: 400 providers"}, headers=ORIGIN,
                      follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].endswith("#my-note")
    assert "message=" in done.headers["location"]
    note = my_note(unescape(admin.get("/meetings/6").text))
    assert IMPROVED in note and "Earlier versions" in note and "- Dana: 400 providers" in note
    stdin = world.service.ask_llm.calls[0]["stdin_text"]
    assert "- Dana: 400 providers" in stdin and "Our CAQH backlog is hurting us" in stdin


def test_an_earlier_version_can_be_restored(world):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/notes/enhance", data={"body": "- Dana: 400 providers"}, headers=ORIGIN)
    version = re.search(r'action="/meetings/6/notes/versions/(\d+)/restore"', admin.get("/meetings/6").text).group(1)
    admin.post(f"/meetings/6/notes/versions/{version}/restore", headers=ORIGIN)
    notes = NotesStore(world.settings.data_dir / "dialo.db")
    user = world.accounts.users.by_email(ADMIN).id
    assert notes.get(6, user).body == "- Dana: 400 providers"
    assert [v.body for v in notes.versions(6, user)][0] == IMPROVED                  # nothing is ever lost


def test_improve_needs_notes_first_and_says_so(world):
    admin = world.client(ADMIN)
    empty = admin.post("/meetings/6/notes/enhance", data={"body": ""}, headers=ORIGIN, follow_redirects=False)
    assert "error=" in empty.headers["location"] and world.service.ask_llm.calls == []


def test_a_failed_improvement_leaves_my_notes_alone(world):
    class Broken:
        def complete_json(self, **kwargs):
            raise LlmError("Claude CLI timed out after 60s")
    world.service.ask_llm = Broken()
    admin = world.client(ADMIN)
    failed = admin.post("/meetings/6/notes/enhance", data={"body": "keep me"}, headers=ORIGIN, follow_redirects=False)
    assert "error=" in failed.headers["location"]
    user = world.accounts.users.by_email(ADMIN).id
    assert NotesStore(world.settings.data_dir / "dialo.db").get(6, user).body == "keep me"


def test_versions_and_improving_are_private_and_need_the_meeting(world):
    admin = world.client(ADMIN)
    admin.post("/meetings/6/notes/enhance", data={"body": "- Dana: 400 providers"}, headers=ORIGIN)
    version = re.search(r'action="/meetings/6/notes/versions/(\d+)/restore"', admin.get("/meetings/6").text).group(1)
    sam = world.client(SAM)
    refused = sam.post(f"/meetings/6/notes/versions/{version}/restore", headers=ORIGIN, follow_redirects=False)
    assert "error=" in refused.headers["location"]
    sam.post("/meetings/6/notes/enhance", data={"body": "sam's"}, headers=ORIGIN)
    assert len(world.service.ask_llm.calls) == 1
