"""Delivering recaps and deal warnings to Teams channels, and deal warnings by email.

Each pass works out what is due, as the email worker does: recaps of meetings that ended in the last day and were
analysed after they ended, and warnings first seen in the last two days that are still open. Every post and email is
claimed in the email send log before it goes (`email_log.reserve`), under a key naming the item and the channel or
person, so it never goes twice; a failure waits out the same backoff as emails, and a post whose answer was lost is
left for a person to check (never sent again by itself). The Emails page lists them with the emails; an admin posts or
sends one again under Settings > Deal warnings and Teams (`post_for_key`, `email_for_key`).

Where things go: a recap to its owner's own channel and the team channel; a warning to the channels of the people
it notifies (see `DealAlerts.recipients`), each as that person is told it (`DealAlerts.told`), and the team channel,
when the warning was first seen after that channel was saved (a newly saved channel gets new warnings, not the open
backlog). Warning emails go the same way, as each person is told it. Nothing posts until a person or an admin saves
a link, and a private meeting is never posted, neither as a recap nor as a warning's evidence. A recap carries the
notes as people edited them, as Dialo's recap emails do.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from dialo_intel import heartbeat
from dialo_intel.deal_alert_runner import DealAlerts
from dialo_intel.deal_alert_store import AlertSettings, StoredWarning
from dialo_intel.email_layout import Frame, Section, layout, plain
from dialo_intel.email_log import EmailLog
from dialo_intel.meeting_view import stored_title
from dialo_intel.models import StoredAnalysis
from dialo_intel.notes_overlay import outbound
from dialo_intel.notify import Brand, Email
from dialo_intel.recording_plan import company_domains, is_external
from dialo_intel.teams_cards import recap_card, warning_card
from dialo_intel.teams_post import TEAM, TeamsChannels, channel_label, personal, post_card
from dialo_intel.user_tz import as_datetime

log = logging.getLogger("dialo.alerts")
LOOP_NAME = "deal warnings and Teams"       # the background loop's heartbeat (alerts_hub)
RECAP_WITHIN = timedelta(hours=24)          # from when the meeting ended
WARNING_WITHIN = timedelta(days=2)          # from when the warning was first seen
SENT_BY = "automatic"
REFUSALS = {"sent": "That post is already in the channel.",
            "sending": "That post may already be in the channel: check it in Teams.",
            "waiting": "That post failed and Dialo will try it again later.",
            "gave up": "Dialo gave up on that post."}


def recap_key(meeting_id: int, owner_key: str) -> str:
    """A recap's send key for one channel (meeting_purge scrubs these when the meeting is deleted)."""
    return f"teams:recap:{int(meeting_id)}:{owner_key}"


@dataclass(frozen=True)
class Post:
    key: str
    kind: str                     # teams_recap / teams_warning
    url: str
    title: str                    # what the send log shows as the subject
    card: dict

    @property
    def label(self) -> str:
        return f"Teams channel {channel_label(self.url)}"


class AlertDelivery:
    def __init__(self, alerts: DealAlerts, channels: TeamsChannels, email_log: EmailLog, brand: Brand,
                 transport: httpx.BaseTransport | None = None, mail_worker=None) -> None:
        self.alerts, self.channels, self.email_log, self.brand = alerts, channels, email_log, brand
        self.transport, self.mail_worker = transport, mail_worker

    @property
    def service(self):
        return self.alerts.service

    def _private(self, meeting_id: int | None) -> bool:
        return meeting_id is not None and self.alerts.privacy.private.is_private(meeting_id)

    def _saved_by(self, owner_key: str, first_seen: str | None) -> bool:
        """Whether this channel was saved by the time a warning was first seen (always, with no warning)."""
        if first_seen is None:
            return True
        saved, seen = self.channels.saved_at(owner_key), as_datetime(first_seen)
        return saved is not None and seen is not None and saved <= seen

    def _targets(self, people, first_seen: str | None = None) -> list[tuple[str, str]]:
        """(channel owner, link) for these people's own channels and the team's, each link once; for a warning,
        only channels saved by the time it was first seen."""
        owners = [personal(u.id) for u in people] + [TEAM]
        links = [(owner, self.channels.url(owner)) for owner in owners if self._saved_by(owner, first_seen)]
        return [(owner, url) for n, (owner, url) in enumerate(links)
                if url and all(url != earlier for _o, earlier in links[:n])]

    # ---- what is due -------------------------------------------------------------------------------------------
    def due_recaps(self, now: datetime) -> list[StoredAnalysis]:
        """Meetings that ended in the last day and were analysed after they ended, newest analysis first. Only reports
        analysed in that day can be due, so only those are read."""
        store, since = self.service.store, now - RECAP_WITHIN
        recent = [key for key, at in store.analyzed_times(store.keys()).items() if at >= since]
        due = []
        for stored in sorted(store.get_many(recent).values(), key=lambda s: s.analyzed_at, reverse=True):
            ended = stored.meeting.ended_at
            if (ended is not None and stored.meeting.meeting_id is not None and stored.analyzed_at >= ended
                    and timedelta(0) <= now - ended <= RECAP_WITHIN and not self._private(stored.meeting.meeting_id)):
                due.append(stored)
        return due

    def recap_post(self, stored: StoredAnalysis, owner_key: str, url: str, options: AlertSettings) -> Post:
        link = self.brand.url(f"/meetings/{int(stored.meeting.meeting_id)}")
        card = recap_card(outbound(self.service, stored) or stored, link, quotes=options.teams_quotes,
                          scores=options.teams_scores)
        return Post(recap_key(stored.meeting.meeting_id, owner_key), "teams_recap", url,
                    f"Recap in Teams: {stored_title(stored)}", card)

    def _recaps_of(self, stored: StoredAnalysis, options: AlertSettings) -> list[Post]:
        """The recap's posts still to go (a card is built only for a channel that hasn't had it)."""
        owner = self.alerts.accounts.users.by_engine_account(stored.meeting.owner_id) \
            if stored.meeting.owner_id is not None else None
        people = [owner] if owner is not None and owner.active else []
        return [self.recap_post(stored, owner_key, url, options) for owner_key, url in self._targets(people)
                if not self.email_log.already_sent(recap_key(stored.meeting.meeting_id, owner_key))]

    def recap_posts(self, now: datetime, options: AlertSettings) -> list[Post]:
        posts = []
        for stored in self.due_recaps(now):
            try:
                posts += self._recaps_of(stored, options)
            except Exception as error:              # one odd meeting must not stop the pass
                log.warning("Teams recap of meeting %s skipped: %s", stored.meeting.meeting_id,
                            error.__class__.__name__)
        return posts

    def due_warnings(self, now: datetime) -> list[StoredWarning]:
        return [w for w in self.alerts.store.open_since(now - WARNING_WITHIN) if not self._private(w.meeting_id)]

    def warning_post(self, warning: StoredWarning, owner_key: str, url: str) -> Post:
        card = warning_card(warning, self.brand.url(f"/meetings/{warning.meeting_id}"),
                            self.brand.url(f"/accounts/{warning.domain}"))
        return Post(f"teams:warning:{warning.id}:{owner_key}", "teams_warning", url,
                    f"Deal warning in Teams: {warning.account_name}: {warning.label}", card)

    def _warning_posts_of(self, warning: StoredWarning, now: datetime) -> list[Post]:
        """A person's own channel carries the warning as they are told it (`DealAlerts.told`; nothing when they
        aren't told it), the team channel as the team sees it."""
        heard = [(user, told) for user in self.alerts.recipients(warning)
                 for told in [self.alerts.told(user, warning, now)] if told is not None]
        versions = {personal(user.id): told for user, told in heard}
        return [self.warning_post(versions.get(owner_key, warning), owner_key, url)
                for owner_key, url in self._targets([user for user, _told in heard], warning.first_seen)]

    def warning_posts(self, now: datetime) -> list[Post]:
        return [post for warning in self.due_warnings(now) for post in self._warning_posts_of(warning, now)]

    def _told_in(self, owner_key: str, warning: StoredWarning, now: datetime) -> StoredWarning | None:
        """The warning as a channel may carry it: the team's as the team sees it, a person's as they are told it."""
        if owner_key == TEAM:
            return warning
        user = next((u for u in self.alerts.accounts.users.all() if u.active and personal(u.id) == owner_key), None)
        return self.alerts.told(user, warning, now) if user is not None else None

    def post_for_key(self, key: str) -> Post | None:
        """Rebuild a post Dialo already tried from its send key, for an admin's retry: None when the key was never
        tried, its meeting, warning or channel is gone, the meeting is private now, or the channel's owner isn't told
        the warning."""
        parts = (key or "").split(":", 3)
        if len(parts) != 4 or parts[0] != "teams" or not (parts[2].isascii() and parts[2].isdigit()):
            return None
        if self.email_log.send_state(key) is None:
            return None
        kind, ref, owner_key = parts[1], int(parts[2]), parts[3]
        url = self.channels.url(owner_key)
        if not url:
            return None
        if kind == "recap":
            stored = self.service.store.get(ref)
            if stored is None or self._private(stored.meeting.meeting_id):
                return None
            return self.recap_post(stored, owner_key, url, self.alerts.options())
        warning = self.alerts.store.get(ref) if kind == "warning" else None
        if warning is None or self._private(warning.meeting_id):
            return None
        told = self._told_in(owner_key, warning, datetime.now(timezone.utc))
        return self.warning_post(told, owner_key, url) if told is not None else None

    # ---- sending -----------------------------------------------------------------------------------------------
    def post(self, post: Post, now: datetime, manual: bool = False) -> tuple[bool, str]:
        """Claim the post, send it and record how it ended. (False, why) when it was refused or failed."""
        if not manual and self.email_log.already_sent(post.key):
            return False, REFUSALS["sent"]
        refusal = self.email_log.reserve(post.key, post.kind, [post.label], post.title, SENT_BY, now, manual)
        if refusal:
            return False, REFUSALS.get(refusal, "Not posted.")
        result = post_card(post.url, post.card, transport=self.transport)
        self.email_log.finish(post.key, result.ok, "" if result.ok else result.message, now, uncertain=result.uncertain)
        if not result.ok:
            log.warning("Teams post %s not delivered: %s", post.key, result.message)
        return result.ok, result.message

    def _post_all(self, posts: list[Post], now: datetime, stop: threading.Event | None = None) -> int:
        done = 0
        for item in posts:
            if stop is not None and stop.is_set():       # Dialo is stopping: what is left goes in the next pass
                break
            heartbeat.progress(LOOP_NAME)                # a pass of many slow posts is long, but not stalled
            try:
                done += int(self.post(item, now)[0])
            except Exception as error:              # one bad post must not stop the pass
                log.warning("Teams post %s skipped: %s", item.key, error.__class__.__name__)
        return done

    def warning_email(self, warning: StoredWarning, user) -> Email:
        meeting, account = self.brand.url(f"/meetings/{warning.meeting_id}"), self.brand.url(f"/accounts/{warning.domain}")
        heading = f"{warning.account_name}: {warning.label}"
        sections = [Section("Ask on the next call", paragraphs=[warning.question]),
                    Section("Seen in", paragraphs=[warning.meeting_title])]
        frame = Frame(band="⚠️ Deal warning from Dialo", buttons=(("Open the meeting", meeting),
                                                                  ("Open the account", account)),
                      footer=self._footer())
        return Email("deal_risk", f"deal_risk:{warning.id}:{user.id}", (user.email,), f"Deal warning: {heading}",
                     layout(heading, warning.detail, sections, self.brand.logo_url, frame=frame),
                     plain(heading, warning.detail, sections, frame=frame))

    def _footer(self) -> tuple[tuple[str, str], ...]:
        """The usual footer, with the email choice on Profile, where deal warning emails are switched off."""
        mine = ("Deal warning emails", self.brand.url("/profile#teams"))
        return tuple(mine if label == "Email preferences" else (label, url) for label, url in self.brand.footer())

    def email_for_key(self, key: str) -> Email | None:
        """Rebuild a deal warning email Dialo already tried from its send key, for an admin's retry: None when the key
        was never tried, its warning or person is gone, the meeting is private now, or the person isn't told it."""
        parts = (key or "").split(":")
        if len(parts) != 3 or parts[0] != "deal_risk" or not all(p.isascii() and p.isdigit() for p in parts[1:]):
            return None
        if self.email_log.send_state(key) is None:
            return None
        warning, user = self.alerts.store.get(int(parts[1])), self.alerts.accounts.users.by_id(int(parts[2]))
        if warning is None or user is None or not user.active or self._private(warning.meeting_id):
            return None
        told = self.alerts.told(user, warning, datetime.now(timezone.utc))
        return self.warning_email(told, user) if told is not None else None

    def warning_emails(self, now: datetime) -> list[Email]:
        """Each warning to the people it notifies who want warning emails, as each is told it (`DealAlerts.told`)."""
        people = [u for u in self.alerts.accounts.users.all() if u.active]
        domains = company_domains(self.alerts.settings.allowed_email_domains, [u.email for u in people])
        return [self.warning_email(told, user) for w in self.due_warnings(now) for user in self.alerts.recipients(w)
                if self.alerts.store.emails_wanted(user.id) and is_external((user.email.lower(),), domains) is False
                for told in [self.alerts.told(user, w, now)] if told is not None]

    def _email_all(self, now: datetime, stop: threading.Event | None = None) -> int:
        done = 0
        for email in self.warning_emails(now):
            if stop is not None and stop.is_set():
                break
            if self.email_log.already_sent(email.key):
                continue
            heartbeat.progress(LOOP_NAME)
            try:
                done += int(self.mail_worker.send(email, list(email.to), SENT_BY, now=now)[0])
            except Exception as error:
                log.warning("deal warning email %s skipped: %s", email.key, error.__class__.__name__)
        return done

    def run_once(self, now: datetime | None = None, stop: threading.Event | None = None) -> int:
        """One delivery pass; returns how many posts and emails went. `stop` ends it early when Dialo stops.
        With no channel saved there is nothing to post, and the meetings aren't read at all."""
        now = now or datetime.now(timezone.utc)
        options = self.alerts.options()
        done, posting = 0, bool(self.channels.owners())
        if posting and options.teams_recaps:
            done += self._post_all(self.recap_posts(now, options), now, stop)
        if posting and options.teams_warnings:
            done += self._post_all(self.warning_posts(now), now, stop)
        if options.email and self.mail_worker is not None:
            done += self._email_all(now, stop)
        return done
