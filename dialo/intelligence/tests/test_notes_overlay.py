"""People's edits to the AI notes: kept apart from Claude's stored analysis and laid over it wherever the notes are
used. Fictional people and companies only."""
import threading

import pytest

from dialo_intel.notes_overlay import apply, item_key, item_rows
from dialo_intel.notes_overlay_store import MAX_ADDED, EditError, Editor, NotesOverlayStore
from tests.test_recap_format import stored

ASHA = Editor(user_id=3, name="Asha Rao")
BEN = Editor(user_id=4, name="Ben Kumar")
TWO_ITEMS = [{"owner": "Atlas", "task": "Send proposal", "due": "Friday", "quote": "I'll send a proposal by Friday"},
             {"owner": "Dana (Northwind)", "task": "Share the roster", "due": "", "quote": "we'll share the roster"}]


@pytest.fixture
def store(tmp_path):
    return NotesOverlayStore(tmp_path / "d.db")


def keys_of(report):
    return [item_key(report, i) for i in report.analysis.action_items]


def test_a_summary_edit_is_laid_over_and_claudes_analysis_stays_as_it_was(store):
    original = stored()
    store.save_summary(6, "Northwind wants a pilot in January.", ASHA)
    shown = apply(original, store.get(6))
    assert shown.analysis.summary == "Northwind wants a pilot in January."
    assert original.analysis.summary.startswith("Acme Health")
    edit = store.get(6).summary
    assert (edit.by, edit.user_id) == ("Asha Rao", 3) and edit.at is not None


def test_items_can_be_edited_removed_added_and_restored(store):
    report = stored(action_items=TWO_ITEMS)
    first, second = keys_of(report)
    store.save_item(6, f"item:{first}", {"task": "Send the revised proposal", "owner": "Asha", "due": "Monday"}, ASHA)
    store.remove_item(6, f"item:{second}", BEN)
    added = store.add_item(6, {"task": "Book the pilot kickoff", "owner": "Atlas", "due": "next week"}, ASHA)
    items = apply(report, store.get(6)).analysis.action_items
    assert [(i.task, i.owner, i.due) for i in items] == [("Send the revised proposal", "Asha", "Monday"),
                                                         ("Book the pilot kickoff", "Atlas", "next week")]
    assert items[0].quote == "I'll send a proposal by Friday"        # the call's own words stay with the item
    shown, removed = item_rows(report, store.get(6))
    assert [r.part for r in removed] == [f"item:{second}"] and removed[0].edit.by == "Ben Kumar"
    assert [r.added for r in shown] == [False, True]
    store.restore(6, f"item:{second}")
    store.restore(6, f"item:{first}")
    store.remove_item(6, added, ASHA)                                 # an added item is simply gone
    assert apply(report, store.get(6)).analysis.action_items == report.analysis.action_items


def test_an_edit_follows_its_item_not_its_place_in_the_list(store):
    report = stored(action_items=TWO_ITEMS)
    store.save_item(6, f"item:{keys_of(report)[1]}", {"task": "Share the full roster", "owner": "Dana", "due": ""},
                    ASHA)
    reordered = stored(action_items=list(reversed(TWO_ITEMS)))
    assert [i.task for i in apply(reordered, store.get(6)).analysis.action_items] == ["Share the full roster",
                                                                                     "Send proposal"]


def test_edits_survive_a_restart_and_go_with_a_deleted_meeting(tmp_path, store):
    store.save_summary(6, "Pilot in January.", ASHA)
    store.save_summary(7, "Renewal at risk.", ASHA)
    again = NotesOverlayStore(tmp_path / "d.db")
    assert again.get(6).summary.value["text"] == "Pilot in January."
    again.forget_meeting(6)
    assert not store.get(6).edits and store.get(7).summary is not None


def test_many_meetings_load_their_edits_at_once(store):
    store.save_summary(6, "Pilot in January.", ASHA)
    store.save_followup(9, "Next steps", "Hi Dana,\n\nThanks for today.", BEN)
    found = store.for_meetings([6, 7, 9])
    assert set(found) == {6, 9} and found[9].followup.value["subject"] == "Next steps"
    assert store.for_meetings([]) == {}


@pytest.mark.parametrize("save", [
    lambda s: s.save_summary(6, "   ", ASHA),
    lambda s: s.save_summary(6, "x" * 5001, ASHA),
    lambda s: s.save_item(6, "item:" + "a" * 16, {"task": "", "owner": "Atlas", "due": ""}, ASHA),
    lambda s: s.save_item(6, "item:" + "a" * 16, {"task": "t" * 301, "owner": "", "due": ""}, ASHA),
    lambda s: s.save_item(6, "summary", {"task": "Send it", "owner": "", "due": ""}, ASHA),
    lambda s: s.save_item(6, "item:not-a-key", {"task": "Send it", "owner": "", "due": ""}, ASHA),
    lambda s: s.save_followup(6, "Next steps", "", ASHA),
    lambda s: s.save_followup(6, "s" * 201, "Hi", ASHA),
])
def test_edits_that_cant_be_kept_are_refused_with_a_reason(store, save):
    with pytest.raises(EditError) as refused:
        save(store)
    assert str(refused.value)
    assert not store.get(6).edits


def test_only_so_many_items_can_be_added(store):
    for n in range(MAX_ADDED):
        store.add_item(6, {"task": f"Task {n}", "owner": "", "due": ""}, ASHA)
    with pytest.raises(EditError):
        store.add_item(6, {"task": "One too many", "owner": "", "due": ""}, ASHA)


def test_people_adding_items_at_the_same_time_each_keep_their_own(tmp_path):
    stores = [NotesOverlayStore(tmp_path / "d.db") for _ in range(2)]          # two connections, like two workers
    start = threading.Barrier(MAX_ADDED)

    def add(n):
        start.wait()
        stores[n % 2].add_item(6, {"task": f"Task {n}", "owner": "", "due": ""}, ASHA)

    workers = [threading.Thread(target=add, args=(n,)) for n in range(MAX_ADDED)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    added = stores[0].get(6).added
    assert sorted(e.value["task"] for e in added) == sorted(f"Task {n}" for n in range(MAX_ADDED))
    assert len({e.part for e in added}) == MAX_ADDED


def test_a_very_long_editor_name_is_shortened_not_refused(store):
    store.save_summary(6, "Pilot in January.", Editor(user_id=3, name="Asha " * 100))
    assert store.get(6).summary.value["text"] == "Pilot in January."
    assert 0 < len(store.get(6).summary.by) <= 200


def test_text_is_cleaned_of_control_characters_and_odd_line_breaks(store):
    store.save_summary(6, "Pilot\r\nin January.\x07", ASHA)
    store.save_item(6, "item:" + "b" * 16, {"task": "  Send\n the   pack ", "owner": "Asha\t", "due": "Mon"}, ASHA)
    overlay = store.get(6)
    assert overlay.summary.value["text"] == "Pilot\nin January."
    assert overlay.item("b" * 16).value == {"task": "Send the pack", "owner": "Asha", "due": "Mon"}


def test_the_follow_up_draft_edit_replaces_claudes_draft(store):
    store.save_followup(6, "Pilot next steps", "Hi Dana,\r\n\r\nGreat to meet you.", ASHA)
    mail = apply(stored(), store.get(6)).analysis.follow_up_email
    assert (mail.subject, mail.body) == ("Pilot next steps", "Hi Dana,\n\nGreat to meet you.")


def test_copies_that_leave_dialo_say_who_edited_the_notes(store):
    report = stored()
    store.save_followup(6, "Pilot next steps", "Hi Dana", ASHA)
    assert apply(report, store.get(6), mark=True).analysis.summary == report.analysis.summary   # a draft isn't notes
    store.save_item(6, f"item:{keys_of(report)[0]}", {"task": "Send the revised proposal", "owner": "Atlas",
                                                      "due": "Monday"}, BEN)
    store.save_summary(6, "Northwind wants a pilot.", ASHA)
    assert apply(report, store.get(6), mark=True).analysis.summary == \
        "Northwind wants a pilot. (Edited by Ben Kumar and Asha Rao.)"
    assert apply(report, store.get(6)).analysis.summary == "Northwind wants a pilot."


def test_no_edits_means_the_very_same_report(store):
    report = stored()
    assert apply(report, store.get(6)) is report
