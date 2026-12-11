"""Tracker alerts: when a tracker comes up in a meeting, the people its admin chose hear about it under the bell
and, when Dialo's email is set up, by email.

Each person hears once per tracker and meeting (the bell's dedupe key), however often the meeting is scanned again,
and only about meetings they may open: a private meeting reaches only the people who were part of it.
"""
from __future__ import annotations

import logging
import threading

from dialo_intel.email_layout import Section, layout, plain
from dialo_intel.meeting_view import stored_title
from dialo_intel.tracker_defs import Hit, Tracker

log = logging.getLogger("dialo.trackers")
SNIPPET = 140


def _snippet(text: str) -> str:
    return text if len(text) <= SNIPPET else text[:SNIPPET - 1].rstrip() + "…"


class TrackerAlerts:
    def __init__(self, service, accounts, access, notifications, mailer=None) -> None:
        self.service, self.accounts, self.access = service, accounts, access
        self.notifications, self.mailer = notifications, mailer

    def _title(self, meeting_id: int) -> str:
        stored = self.service.store.get(meeting_id)
        return stored_title(stored) if stored is not None else "a meeting"

    def _recipients(self, tracker: Tracker, meeting_id: int, allowed: dict) -> list:
        """The tracker's people who may open the meeting; `allowed` keeps each person's answer for this send, so
        someone following several trackers is checked once."""
        found = []
        for user_id in tracker.alert_to:
            if user_id not in allowed:
                user = self.accounts.users.by_id(user_id)
                allowed[user_id] = (user if user is not None and user.active and self.access.can_read(user, meeting_id)
                                    else None)
            if allowed[user_id] is not None:
                found.append(allowed[user_id])
        return found

    def _bell(self, user, tracker: Tracker, hit: Hit, meeting_id: int, title: str) -> bool:
        text = f"{tracker.name} came up in {title}: “{_snippet(hit.quote)}”"
        return self.notifications.add(user.id, "tracker", text, meeting_id=meeting_id, at_seconds=hit.seconds,
                                      dedupe=f"tracker:{tracker.id}:{meeting_id}:{user.id}")

    def send(self, meeting_id: int, trackers: list[Tracker], hits: list[Hit]) -> int:
        """Tell each tracker's recipients about its first hit in this meeting. Returns how many notices were new."""
        first: dict[int, Hit] = {}
        for hit in hits:
            first.setdefault(hit.tracker_id, hit)
        title, news, people, allowed = self._title(meeting_id), {}, {}, {}
        for tracker in (t for t in trackers if t.id in first and t.alert_to):
            for user in self._recipients(tracker, meeting_id, allowed):
                if self._bell(user, tracker, first[tracker.id], meeting_id, title):
                    news.setdefault(user.id, []).append((tracker, first[tracker.id]))
                    people[user.id] = user
        if self.mailer is not None:
            for user_id, found in news.items():
                self.mailer.send_later(people[user_id], title, meeting_id, found)
        return sum(len(found) for found in news.values())


class TrackerMailer:
    """The tracker alert email, sent through the emails builder's claim-first send log (never twice)."""

    def __init__(self, service, accounts, settings) -> None:
        from dialo_intel.email_log import EmailLog
        from dialo_intel.email_worker import EmailWorker
        from dialo_intel.mailer import load_mail_config, make_mailer
        from dialo_intel.notify import Brand

        config = load_mail_config()
        self.base, self.logo_url = settings.public_url.rstrip("/"), config.logo_url
        self.worker = (EmailWorker(service, accounts, settings, EmailLog(settings.data_dir / "dialo.db"),
                                   make_mailer(config), Brand(self.base, config.logo_url))
                       if config.configured else None)

    def email(self, user, title: str, meeting_id: int, found: list[tuple[Tracker, Hit]]):
        from dialo_intel.notify import Email

        names = ", ".join(t.name for t, _hit in found)
        heading = f"{names} came up in {title}"
        sections = [Section(t.name, paragraphs=[f"{h.speaker} at {h.label}: “{h.quote}”"]) for t, h in found]
        button = ("Open the meeting", f"{self.base}/meetings/{int(meeting_id)}?t={int(found[0][1].seconds)}")
        intro = "A tracker you follow came up in a meeting. You get this because an admin added you to its alerts."
        key = f"tracker:{int(meeting_id)}:{user.id}:{'-'.join(str(t.id) for t, _hit in found)}"
        return Email("tracker", key, (user.email,), heading[:200],
                     layout(heading, intro, sections, self.logo_url, button),
                     plain(heading, intro, sections, button), "Dialo")

    def send_later(self, user, title: str, meeting_id: int, found: list[tuple[Tracker, Hit]]) -> None:
        if self.worker is None:
            return
        email = self.email(user, title, meeting_id, found)

        def run():
            try:
                self.worker.send(email, [user.email], sent_by="Dialo trackers")
            except Exception as error:          # an email problem never stops the scan
                log.warning("tracker email %s failed: %s", email.key, error.__class__.__name__)

        threading.Thread(target=run, daemon=True, name="dialo-tracker-email").start()
