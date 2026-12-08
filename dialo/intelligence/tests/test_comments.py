"""Comments on a meeting: pinned to a moment, @mentions, replies, edit and delete, and who may comment."""
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel.comment_view import moment, render_body, snippet
from dialo_intel.comments_store import CommentError, CommentStore, clean_seconds, find_mentions
from tests.collab_world import ADMIN, ANA, BEN, MANAGER, MEETING, SAM, browser, comment, make_world, user
from tests.fakes import ORIGIN


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


def notes_of(world, email):
    return world.notifier.store.recent(user(world, email).id)


def test_a_comment_pinned_to_a_moment_notifies_the_person_mentioned(world):
    done = comment(browser(world, SAM), "@ana can you check the price at this point?", at="65.2")
    assert done.status_code == 303 and "Comment posted" in unquote_plus(done.headers["location"])
    [note] = notes_of(world, ANA)
    assert note.kind == "mention" and note.link == f"/meetings/{MEETING}?t=65#comments" and "sam mentioned you" in note.text
    assert world.mailer.sent and world.mailer.sent[0][0] == ANA
    thread = world.notifier.comments.thread(MEETING)
    assert thread[0].at_seconds == 65.2 and thread[0].mentions == (user(world, ANA).id,)


def test_someone_who_cant_open_the_meeting_isnt_notified_and_the_writer_is_told(world):
    done = comment(browser(world, SAM), "@ben have a look")
    assert "ben can't open this meeting" in unquote_plus(done.headers["location"])
    assert notes_of(world, BEN) == [] and world.mailer.sent == []


def test_the_owner_hears_about_comments_and_authors_about_replies(world):
    comment(browser(world, MANAGER), "Good discovery questions here")
    [note] = notes_of(world, SAM)
    assert note.kind == "comment" and "commented on your meeting" in note.text
    top = world.notifier.comments.thread(MEETING)[0]
    comment(browser(world, SAM), "Thanks!", parent_id=str(top.id))
    assert [n.kind for n in notes_of(world, MANAGER)] == ["reply"]
    reply = world.notifier.comments.thread(MEETING)[0].replies[0]
    comment(browser(world, MANAGER), "One more", parent_id=str(reply.id))       # a reply to a reply joins the thread
    assert [c.id for c in world.notifier.comments.thread(MEETING)[0].replies][-1] > reply.id
    assert all(n.actor_id != user(world, SAM).id or n.kind != "comment" for n in notes_of(world, SAM))


def test_only_people_who_may_read_the_meeting_comment(world):
    done = comment(browser(world, BEN), "sneaky")
    assert done.headers["location"].startswith("/?") and world.notifier.comments.count(MEETING) == 0


def test_edit_and_delete_own_and_admins_delete_any(world):
    comment(browser(world, SAM), "first")
    cid = world.notifier.comments.thread(MEETING)[0].id
    path = f"/meetings/{MEETING}/comments/{cid}"
    edited = browser(world, MANAGER).post(f"{path}/edit", data={"body": "hijack"}, headers=ORIGIN, follow_redirects=False)
    assert "only edit your own" in unquote_plus(edited.headers["location"])
    browser(world, SAM).post(f"{path}/edit", data={"body": "first, edited @ana"}, headers=ORIGIN)
    assert world.notifier.comments.get(cid).body == "first, edited @ana" and notes_of(world, ANA)
    refused = browser(world, MANAGER).post(f"{path}/delete", headers=ORIGIN, follow_redirects=False)
    assert "only delete your own" in unquote_plus(refused.headers["location"])
    browser(world, ADMIN).post(f"{path}/delete", headers=ORIGIN)
    assert world.notifier.comments.get(cid).deleted
    assert any(a["action"] == "deleted a comment" for a in world.accounts.users.audit(10))


def test_comments_show_escaped_on_the_meeting_page_with_mentions(world):
    comment(browser(world, SAM), "<script>alert(1)</script> over to @ana", at="12")
    page = browser(world, SAM).get(f"/meetings/{MEETING}").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "<script>alert(1)" not in page
    assert '<span class="mention">@ana</span>' in page and "at 0:12" in page and "/static/comments.js" in page


def test_bad_comments_are_refused_with_a_reason(world):
    long = comment(browser(world, SAM), "x" * 2001)
    assert "at most 2000" in unquote_plus(long.headers["location"])
    empty = comment(browser(world, SAM), "   ")
    assert "Write something" in unquote_plus(empty.headers["location"])


def test_colleagues_for_autocomplete_need_a_session(world):
    names = [p["name"] for p in browser(world, SAM).get("/colleagues.json").json()]
    assert "ana" in names and "boss" in names
    from fastapi.testclient import TestClient
    anonymous = TestClient(world.app, base_url="http://127.0.0.1:3220")
    assert anonymous.get("/colleagues.json", follow_redirects=False).status_code == 303


def test_mentions_and_rendering_rules():
    people = [(1, "Ann"), (2, "Ann Lee"), (3, "bob")]
    assert find_mentions("hi @Ann Lee and @bob, not email@bob.com", people) == (2, 3)
    assert find_mentions("@annex", people) == ()
    twins = [(1, "Ann"), (2, "Ann Lee"), (4, "ann lee"), (3, "bob")]         # two people answer to "Ann Lee"
    assert find_mentions("@Ann Lee and @bob", twins) == (3,)                  # neither of them, and not Ann either
    html = str(render_body("a <b> @Ann Lee\nnext", ["Ann Lee"]))
    assert "&lt;b&gt;" in html and '<span class="mention">@Ann Lee</span>' in html and "<br>" in html
    assert snippet("word " * 100).endswith("…") and moment(None) == "" and moment(3725) == "at 1:02:05"
    assert clean_seconds("12.34") == 12.3 and clean_seconds("-1") is None and clean_seconds("x") is None


def test_the_store_keeps_threads_one_level_deep(tmp_path):
    store = CommentStore(tmp_path / "c.db")
    top = store.add(1, 10, "top")
    reply = store.add(1, 11, "reply", parent_id=top.id)
    deeper = store.add(1, 10, "deeper", parent_id=reply.id)
    assert deeper.parent_id == top.id
    with pytest.raises(CommentError):
        store.add(2, 10, "wrong meeting", parent_id=top.id)
    assert store.delete(top.id, 10) and [c.id for c in store.thread(1)] == [top.id]   # kept: it has replies
    assert store.thread(1)[0].deleted and store.count(1) == 2
    lone = store.add(3, 10, "alone")
    store.delete(lone.id, 99, admin=True)
    assert store.thread(3) == []
    store.forget_meeting(1)
    assert store.thread(1) == []
