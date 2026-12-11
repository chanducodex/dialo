"""The bell: notifications about mentions, comments, replies, shared meetings and finished reports.

`Notifier` creates them. Nobody is notified about a meeting they can't open: a mention of someone who can't
read the meeting is refused (and the writer is told), and every notification is checked against
`MeetingAccess` when it's made. Mentions can also go by email, once, when Dialo's email is set up and the
person hasn't switched it off.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dialo_intel.accounts import Accounts
from dialo_intel.comment_view import moment, snippet
from dialo_intel.comments_store import Comment, CommentStore
from dialo_intel.config import Settings
from dialo_intel.email_layout import Section, layout, plain
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import MeetingAccess

log = logging.getLogger("dialo.notifications")
ACTION_WORDS = {"mention": "mentioned you", "reply": "replied to you", "comment": "commented on your meeting"}
FRESH_ALERT = timedelta(minutes=20)      # a browser alert only for something this recent
ALERT_KINDS = ("notetaker", "mention", "reply")     # what may pop up as a browser alert
BELL_CHECK_MAX = timedelta(hours=12)     # how long one page load keeps checking the bell (at most half the idle time)


def _title(row: dict) -> str:
    title = ((row or {}).get("data") or {}).get("title")
    return title or "a meeting"


class MentionMailer:
    """Sends the short "you were mentioned" email through the emails builder's claim-first send log."""

    def __init__(self, service: DialoService, accounts: Accounts, settings: Settings) -> None:
        from dialo_intel.email_log import EmailLog
        from dialo_intel.email_worker import EmailWorker
        from dialo_intel.mailer import load_mail_config, make_mailer
        from dialo_intel.notify import Brand

        config = load_mail_config()
        self.base = os.environ.get("DIALO_PUBLIC_URL", "").strip() or f"http://dialo.localhost:{settings.port}"
        self.worker = (EmailWorker(service, accounts, settings, EmailLog(settings.data_dir / "dialo.db"),
                                   make_mailer(config), Brand(self.base, config.logo_url))
                       if config.configured else None)

    def email(self, user, actor, title: str, comment: Comment, link: str):
        from dialo_intel.notify import Email

        heading = f"{actor.display_name} mentioned you"
        intro = f"On {title} {moment(comment.at_seconds)}".strip()
        sections = [Section("What they wrote", paragraphs=[snippet(comment.body, 600)])]
        button = ("Open the meeting", self.base + link)
        return Email("mention", f"mention:{comment.id}:{user.id}", (user.email,), f"{heading} on {title}",
                     layout(heading, intro, sections, "", button), plain(heading, intro, sections, button),
                     f"{actor.display_name} ({actor.email}) via Dialo")       # a copied name can't pass as its owner

    def send_later(self, user, actor, title: str, comment: Comment, link: str) -> None:
        if self.worker is None:
            return
        email = self.email(user, actor, title, comment, link)

        def run():
            try:
                self.worker.send(email, [user.email], sent_by=actor.email)
            except Exception as error:          # an email problem must never break commenting
                log.warning("mention email %s failed: %s", email.key, error.__class__.__name__)

        threading.Thread(target=run, daemon=True, name="dialo-mention-email").start()


class Notifier:
    def __init__(self, service: DialoService, accounts: Accounts, access: MeetingAccess, store: NotificationStore,
                 comments: CommentStore, mailer=None) -> None:
        self.service, self.accounts, self.access = service, accounts, access
        self.store, self.comments, self.mailer = store, comments, mailer

    def _plan(self, comment: Comment, row: dict, actor) -> dict[int, str]:
        """Who hears about a comment, and why: a mention beats a reply beats "on your meeting"."""
        plan = {user_id: "mention" for user_id in comment.mentions}
        if comment.parent_id is not None:
            parent = self.comments.get(comment.parent_id)
            if parent is not None:
                plan.setdefault(parent.user_id, "reply")
        owner = self.accounts.users.by_engine_account(row.get("user_id")) if row.get("user_id") is not None else None
        if owner is not None:
            plan.setdefault(owner.id, "comment")
        plan.pop(actor.id, None)
        return plan

    def comment_events(self, comment: Comment, row: dict, actor) -> list[str]:
        """Notify everyone a comment concerns; returns the names of mentioned people who can't open it."""
        title, unreachable = _title(row), []
        link = f"/meetings/{comment.meeting_id}" + (f"?t={int(comment.at_seconds)}" if comment.at_seconds is not None
                                                    else "") + "#comments"
        for user_id, kind in self._plan(comment, row, actor).items():
            user = self.accounts.users.by_id(user_id)
            if user is None or not user.active:
                continue
            if not self.access.can_read(user, comment.meeting_id):
                if kind == "mention":
                    unreachable.append(user.display_name)
                continue
            text = f"{actor.display_name} {ACTION_WORDS[kind]} on {title}: “{snippet(comment.body)}”"
            added = self.store.add(user.id, kind, text, actor_id=actor.id, meeting_id=comment.meeting_id,
                                   comment_id=comment.id, at_seconds=comment.at_seconds,
                                   dedupe=f"{kind}:{comment.id}:{user.id}")
            if added and kind == "mention" and self.mailer is not None and self.store.mentions_by_email(user.id):
                self.mailer.send_later(user, actor, title, comment, link)
        return unreachable

    def shared(self, meeting_id: int, row: dict, target, actor) -> None:
        self.store.add(target.id, "shared", f"{actor.display_name} shared {_title(row)} with you", actor_id=actor.id,
                       meeting_id=meeting_id)

    def analysis_ready(self, meeting_id: int, _source=None, _lines=None) -> None:
        """A service listener: tell the meeting's owner its report is ready."""
        try:
            stored = self.service.store.get(meeting_id)
            owner = self.accounts.users.by_engine_account(stored.meeting.owner_id) if stored else None
            if owner is None or not owner.active:
                return
            title = stored.meeting.title or "your meeting"
            self.store.add(owner.id, "analysis", f"Notes are ready for {title}: lead score "
                           f"{stored.analysis.lead_score.score}, {stored.analysis.sentiment.overall}",
                           meeting_id=meeting_id, dedupe=f"analysis:{meeting_id}:{stored.analyzed_at.isoformat()}")
        except Exception as error:               # a notification must never fail an analysis
            log.warning("report-ready notification for %s failed: %s", meeting_id, error.__class__.__name__)


def _alert(note) -> dict | None:
    """What a browser alert shows for a notification: fresh ones only, so an old unread one never pops up."""
    if note is None:
        return None
    try:
        made = datetime.fromisoformat(note.created_at)
    except ValueError:
        made = None
    fresh = made is not None and datetime.now(timezone.utc) - made <= FRESH_ALERT
    return {"id": note.id, "kind": note.kind, "text": note.text, "link": note.link, "fresh": fresh}


def build_notifier(service: DialoService, accounts: Accounts, settings: Settings, access: MeetingAccess,
                   mailer=None) -> Notifier:
    data = settings.data_dir / "dialo.db"
    return Notifier(service, accounts, access, NotificationStore(data), CommentStore(data),
                    mailer if mailer is not None else MentionMailer(service, accounts, settings))


def notifications_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                         access: MeetingAccess, notifier: Notifier | None = None) -> APIRouter:
    notifier = notifier or build_notifier(service, accounts, settings, access)
    store = notifier.store
    page.templates.env.globals["unread_notifications"] = lambda user: store.unread_count(user.id) if user else 0
    service.analysis_listeners = (*getattr(service, "analysis_listeners", ()), notifier.analysis_ready)
    router = APIRouter(prefix="/notifications")

    @router.get("", response_class=HTMLResponse)
    def notifications(request: Request):
        user = current_user(request)
        items = store.recent(user.id)
        names = {u.id: u.display_name for u in accounts.users.all()}
        return page(request, "notifications.html", items=items, names=names,
                    mentions_email=store.mentions_by_email(user.id), mail_on=notifier.mailer is not None
                    and getattr(notifier.mailer, "worker", True) is not None)

    # Every check counts as using the session, so a tab left open checks for at most half the idle time: a forgotten
    # tab can't keep a session alive much past the idle timeout an admin chose.
    check_for = min(BELL_CHECK_MAX, timedelta(hours=settings.session_idle_hours) / 2)

    @router.get("/unread.json")
    def unread(request: Request):
        """The bell's count for the frame script's 30-second check, the newest unread notification worth a browser
        alert (a newer one of another kind never hides it), and how long the page should keep checking."""
        user = current_user(request)
        latest = next((n for n in store.recent(user.id, limit=20) if not n.read and n.kind in ALERT_KINDS), None)
        return {"unread": store.unread_count(user.id), "latest": _alert(latest),
                "check_for_s": int(check_for.total_seconds())}

    @router.post("/{notification_id}/open")
    def open_one(request: Request, notification_id: int):
        user = current_user(request)
        found = store.get(user.id, notification_id)
        if found is None:
            return go("/notifications", error="That notification doesn't exist.")
        store.mark_read(user.id, notification_id)
        return RedirectResponse(found.link, status_code=303)

    @router.post("/read-all")
    def read_all(request: Request):
        count = store.mark_all_read(current_user(request).id, datetime.now(timezone.utc))
        return go("/notifications", message=f"Marked {count} as read." if count else "Nothing unread.")

    @router.post("/preferences")
    def preferences(request: Request, mentions_email: str = Form("")):
        store.set_mentions_by_email(current_user(request).id, mentions_email == "on")
        return go("/notifications", message="Saved.")

    return router
