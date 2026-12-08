"""A Dialo for the collaboration tests: comments, notifications and private meetings, with real people.

People: an admin, a manager, Sam (who recorded meeting 40), Ana (an admin-added colleague on Sam's invite),
Ben (a colleague who wasn't there) and Gia (who Sam shares the meeting with by name)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dialo_intel import web
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.web_comments import comments_router
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_notifications import build_notifier, notifications_router
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN, MANAGER, SAM = "admin@example.test", "boss@example.test", "sam@example.test"
ANA, BEN, GIA = "ana@example.test", "ben@example.test", "gia@example.test"
MEETING = 40
TITLE = "Pricing call with Acme"


class FakeMailer:
    worker = object()

    def __init__(self):
        self.sent = []

    def send_later(self, user, actor, title, comment, link):
        self.sent.append((user.email, actor.email, title, comment.id, link))


def make_world(tmp_path, monkeypatch) -> World:
    templates = make_templates()
    monkeypatch.setattr(web, "make_templates", lambda: templates)      # the app and these routers share one page
    w = World(tmp_path)
    admin = w.sign_in(ADMIN)[0]
    w.browsers = {ADMIN: w.client(ADMIN)}
    for email in (MANAGER, SAM, BEN, GIA):
        w.browsers[email] = w.client(email)
    w.accounts.invite(admin, ANA, "member")                          # admin-added: may use the invite rule
    w.browsers[ANA] = w.client(ANA)
    w.accounts.set_role(admin, w.accounts.users.by_email(MANAGER).id, "manager")
    sam = w.engine_of(SAM)
    row = dict(ROW, id=MEETING, user_id=sam.account, native_meeting_id="777", platform="teams",
               data={"title": TITLE, "attendees": [{"email": ANA}, {"email": SAM}]})
    sam.rows = [row]
    w.service.store.remember_meetings([row])
    now = datetime.now(timezone.utc)
    w.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id="777", meeting_id=MEETING, owner_id=sam.account, title=TITLE,
                           started_at=now - timedelta(hours=1)),
        transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE), analyzed_at=now))
    page, access = Pages(templates), MeetingAccess(w.service, w.accounts)
    w.mailer = FakeMailer()
    w.notifier = build_notifier(w.service, w.accounts, w.settings, access, mailer=w.mailer)
    w.access = access
    w.use_router(comments_router(w.service, w.accounts, w.settings, page, access, w.notifier))
    w.use_router(notifications_router(w.service, w.accounts, w.settings, page, access, w.notifier))
    return w


def browser(world: World, email: str):
    """The person's signed-in browser (signing in again and again trips the sign-in rate limit)."""
    return world.browsers[email]


def user(world: World, email: str):
    return world.accounts.users.by_email(email)


def make_private(world: World, on: bool = True):
    return browser(world, SAM).post(f"/meetings/{MEETING}/private", data={"private": "on" if on else ""},
                                  headers=ORIGIN, follow_redirects=False)


def comment(browser, body: str, **fields):
    return browser.post(f"/meetings/{MEETING}/comments", data={"body": body, **fields}, headers=ORIGIN,
                        follow_redirects=False)
