"""The done state of action items, kept next to the follow-up templates in the same database."""
from dialo_intel.followup_store import FollowUpStore, FollowUpStyle


def test_marking_an_item_done_survives_a_restart_and_can_be_undone(tmp_path):
    path = tmp_path / "d.db"
    store = FollowUpStore(path)
    assert store.done_keys(["a1", "b2"]) == frozenset()
    store.set_done("a1", 7, True)
    store.set_done("a1", 8, True)                                  # again, by someone else: still one row, still done
    assert store.done_keys(["a1", "b2"]) == frozenset({"a1"})
    assert FollowUpStore(path).done_keys(["a1"]) == frozenset({"a1"})
    store.set_done("a1", 7, False)
    assert store.done_keys(["a1"]) == frozenset()


def test_only_the_asked_for_keys_come_back_and_none_is_fine(tmp_path):
    store = FollowUpStore(tmp_path / "d.db")
    store.set_done("a1", 1, True)
    store.set_done("zz", 1, True)
    assert store.done_keys(["a1"]) == frozenset({"a1"})
    assert store.done_keys([]) == frozenset()


def test_the_follow_up_templates_still_work_beside_it(tmp_path):
    store = FollowUpStore(tmp_path / "d.db")
    store.save(5, FollowUpStyle(tone="brief"))
    store.set_done("a1", 5, True)
    assert store.get(5).tone == "brief"
