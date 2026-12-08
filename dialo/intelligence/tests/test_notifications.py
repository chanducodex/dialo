"""The bell: notifications are listed, opened at the right place, marked read, and made by the right events."""
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel.notifications_store import NotificationStore
from tests.collab_world import ANA, GIA, MANAGER, MEETING, SAM, browser, comment, make_private, make_world, user
from tests.fakes import ORIGIN


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


def test_the_bell_counts_unread_and_opening_one_goes_to_the_moment(world):
    comment(browser(world, SAM), "@ana look here", at="30")
    ana = browser(world, ANA)
    home = ana.get("/home").text
    assert 'href="/notifications"' in home and '<span class="badge">1</span>' in home
    page = unescape(ana.get("/notifications").text)
    assert "sam mentioned you" in page and "new" in page
    [note] = world.notifier.store.recent(user(world, ANA).id)
    opened = ana.post(f"/notifications/{note.id}/open", headers=ORIGIN, follow_redirects=False)
    assert opened.headers["location"] == f"/meetings/{MEETING}?t=30#comments"
    assert world.notifier.store.unread_count(user(world, ANA).id) == 0
    assert '<span class="badge">' not in ana.get("/home").text


def test_nobody_opens_someone_elses_notification(world):
    comment(browser(world, SAM), "@ana look")
    [note] = world.notifier.store.recent(user(world, ANA).id)
    stolen = browser(world, GIA).post(f"/notifications/{note.id}/open", headers=ORIGIN, follow_redirects=False)
    assert stolen.headers["location"].startswith("/notifications?") and world.notifier.store.unread_count(user(world, ANA).id) == 1


def test_mark_all_read_and_the_email_preference(world):
    comment(browser(world, SAM), "@ana one")
    comment(browser(world, SAM), "@ana two")
    ana = browser(world, ANA)
    done = ana.post("/notifications/read-all", headers=ORIGIN, follow_redirects=False)
    assert "Marked 2 as read" in unquote_plus(done.headers["location"])
    ana.post("/notifications/preferences", data={}, headers=ORIGIN)
    assert not world.notifier.store.mentions_by_email(user(world, ANA).id)
    before = len(world.mailer.sent)
    comment(browser(world, SAM), "@ana three")
    assert len(world.mailer.sent) == before                          # switched off: no email
    assert world.notifier.store.unread_count(user(world, ANA).id) == 1


def test_sharing_a_meeting_and_a_finished_report_notify_people(world):
    browser(world, SAM).post(f"/meetings/{MEETING}/share/grant", data={"user_id": user(world, GIA).id}, headers=ORIGIN)
    [shared] = world.notifier.store.recent(user(world, GIA).id)
    assert shared.kind == "shared" and "shared Pricing call with Acme with you" in shared.text
    for listener in world.service.analysis_listeners:
        listener(MEETING, "whisper", [])
    ready = world.notifier.store.recent(user(world, SAM).id)
    assert ready[0].kind == "analysis" and "Notes are ready" in ready[0].text and ready[0].link == f"/meetings/{MEETING}"


def test_making_a_meeting_private_takes_its_notifications_from_people_who_werent_in_it(world):
    comment(browser(world, MANAGER), "nice")                         # Sam hears about it
    world.notifier.store.add(user(world, MANAGER).id, "comment", "about the meeting", meeting_id=MEETING)
    make_private(world)
    assert world.notifier.store.recent(user(world, MANAGER).id) == []
    assert world.notifier.store.recent(user(world, SAM).id)


def test_the_store_dedupes_prunes_and_refuses_unknown_kinds(tmp_path):
    store = NotificationStore(tmp_path / "n.db")
    assert store.add(1, "mention", "hi", dedupe="m:1:1") and not store.add(1, "mention", "again", dedupe="m:1:1")
    assert not store.add(1, "nonsense", "x") and store.unread_count(1) == 1
    note = store.recent(1)[0]
    assert store.mark_read(1, note.id) and not store.mark_read(1, note.id) and not store.mark_read(2, note.id)
    later = datetime.now(timezone.utc) + timedelta(days=91)
    assert store.prune(later) == 1 and store.recent(1) == []
    store.add(1, "comment", "x", meeting_id=5)
    store.add(2, "comment", "y", meeting_id=5)
    assert store.forget_meeting(5, keep_users={2}) == 1 and [n.user_id for n in store.recent(2)] == [2]
    assert store.get(2, 99999) is None and store.mentions_by_email(9)


def test_the_mention_email_is_built_once_per_comment_and_person_and_sends_nothing_without_mail(world, monkeypatch):
    from dialo_intel.web_notifications import MentionMailer
    for name in ("DIALO_GRAPH_TENANT_ID", "DIALO_GRAPH_CLIENT_ID", "DIALO_GRAPH_CLIENT_SECRET", "DIALO_GRAPH_ENV_FILE",
                 "DIALO_MAIL_SENDER"):
        monkeypatch.delenv(name, raising=False)
    mailer = MentionMailer(world.service, world.accounts, world.settings)
    assert mailer.worker is None
    comment(browser(world, SAM), "@ana <b>check</b> this", at="61")
    note = world.notifier.comments.thread(MEETING)[0]
    email = mailer.email(user(world, ANA), user(world, SAM), "Pricing call with Acme", note, "/meetings/40?t=61#comments")
    assert email.key == f"mention:{note.id}:{user(world, ANA).id}" and email.to == (ANA,)
    assert "&lt;b&gt;check&lt;/b&gt;" in email.html and "at 1:01" in email.text
    assert email.from_name == "sam (sam@example.test) via Dialo"             # a copied name can't pass as its owner
    mailer.send_later(user(world, ANA), user(world, SAM), "Pricing call", note, "/x")      # no mail set up: nothing
