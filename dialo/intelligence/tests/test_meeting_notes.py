"""Personal notes on a meeting: private to each person, saved with a form, shown escaped in the side panel."""
from html import unescape

import pytest

from dialo_intel.notes_store import MAX_NOTE, NotesStore
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meeting_extras import meeting_extras_router
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"


def test_a_note_is_per_person_and_empty_deletes_it(tmp_path):
    store = NotesStore(tmp_path / "n.db")
    assert store.get(6, 1) is None
    saved = store.save(6, 1, "  follow up on pricing  ")
    assert saved.body == "follow up on pricing" and saved.updated_at is not None
    assert store.get(6, 2) is None and store.get(6, 1).body == "follow up on pricing"
    assert store.save(6, 1, "   ") is None and store.get(6, 1) is None


def test_a_note_is_capped_and_forgotten_with_its_meeting(tmp_path):
    store = NotesStore(tmp_path / "n.db")
    assert len(store.save(6, 1, "x" * (MAX_NOTE + 50)).body) == MAX_NOTE
    store.save(6, 2, "mine")
    store.forget_meeting(6)
    assert store.get(6, 1) is None and store.get(6, 2) is None


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.use_router(meeting_extras_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                       MeetingAccess(w.service, w.accounts)))
    return w


def test_notes_are_saved_from_the_meeting_page_and_shown_only_to_their_author(world):
    admin = world.client(ADMIN)
    saved = admin.post("/meetings/6/notes", data={"body": "<script>x</script> call back Thursday"}, headers=ORIGIN,
                       follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"].startswith("/meetings/6?")
    page = admin.get("/meetings/6").text
    assert "call back Thursday" in unescape(page) and "<script>x</script>" not in page and "Last edited" in page
    sam = world.client(SAM)
    assert "call back Thursday" not in unescape(sam.post("/meetings/6/notes", data={"body": "hi"}, headers=ORIGIN).text)


def test_notes_need_read_access_to_the_meeting(world):
    world.client(ADMIN)
    refused = world.client(SAM).post("/meetings/6/notes", data={"body": "sneaky"}, headers=ORIGIN)
    assert "doesn't exist, or it isn't yours" in unescape(refused.text)
