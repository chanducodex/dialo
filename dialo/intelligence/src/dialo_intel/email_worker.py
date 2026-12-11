"""Automatic emails: the recap shortly after a meeting, and the weekly emails on Monday morning.

Both are off until an admin turns them on (Emails page), and nothing is sent unless Microsoft Graph is set
up. Recaps go only to people with Dialo accounts at a company domain who haven't switched them off: the rep,
and (if the admin chose it) colleagues who were invited and didn't decline. Never a raw invite address, so
a list address like all-staff@ can't receive an internal recap. Each email is claimed in the database before
it is sent, so it can't go twice; see `email_log`.
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone, tzinfo

from dialo_intel import heartbeat
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.consent_email import send_due_disclosures
from dialo_intel.email_log import REFUSALS, EmailLog
from dialo_intel.engine_client import EngineError
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.mailer import MailError, MailUncertain, valid_address
from dialo_intel.models import StoredAnalysis
from dialo_intel.notes_overlay import edited_all, outbound
from dialo_intel.notify import Brand, Email, leadership_weekly, manager_weekly, recap_email, rep_weekly, week_of
from dialo_intel.prep_emails import PrepEmails
from dialo_intel.private_store import Privacy
from dialo_intel.recording_plan import company_domains, is_external
from dialo_intel.service import DialoService
from dialo_intel.user_tz import person_zone
from dialo_intel.users import User

log = logging.getLogger("dialo.email")
RECAP_WITHIN = timedelta(hours=24)            # measured from when the meeting ended (or started)
WEEKLY_HOUR = 9                               # Monday 9:00, in each recipient's own time zone
LEASE = timedelta(minutes=5)


class EmailWorker:
    def __init__(self, service: DialoService, accounts: Accounts, settings: Settings, email_log: EmailLog,
                 mailer, brand: Brand, local_tz: tzinfo | None = None) -> None:
        self.service, self.accounts, self.settings = service, accounts, settings
        self.log, self.mailer, self.brand, self.local_tz = email_log, mailer, brand, local_tz
        self.owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.prep = PrepEmails(service, accounts, settings, brand, local_tz)
        self._lock = threading.Lock()
        self.stopping = threading.Event()        # Dialo is shutting down: the pass under way sends nothing more
        self.privacy = Privacy.at(settings.data_dir, service.store)    # team digests skip private meetings
        self.followups = (getattr(service, "follow_up_styles", None)     # action items people ticked off
                          or FollowUpStore(settings.data_dir / "dialo.db"))

    def local(self, now: datetime) -> datetime:
        return now.astimezone(self.local_tz) if self.local_tz else now.astimezone()

    # ---- who gets what ---------------------------------------------------------------------------
    def _receives_recaps(self, user: User | None, domains: frozenset[str]) -> bool:
        return (user is not None and user.active and is_external((user.email.lower(),), domains) is False
                and self.log.preferences(user.id)["recaps"])

    def _invited(self, stored: StoredAnalysis) -> list[str]:
        """The meeting invite's accepted or tentative addresses (the engine keeps the ATTENDEE lines)."""
        engine = self.accounts.engine_for_account(stored.meeting.owner_id) if stored.meeting.owner_id else None
        if engine is None or stored.meeting.meeting_id is None:
            return []
        try:
            row = engine.meeting(stored.meeting.meeting_id)
        except EngineError:
            return []
        return [str(a.get("email") or "").strip().lower() for a in (row.get("data") or {}).get("attendees") or []
                if isinstance(a, dict) and str(a.get("partstat") or "").lower() != "declined"]

    def recap(self, stored: StoredAnalysis, audience: str = "rep") -> Email | None:
        """The recap with its recipients: Dialo accounts only, at a company domain, with recaps on."""
        rep = self.accounts.users.by_engine_account(stored.meeting.owner_id) if stored.meeting.owner_id else None
        if rep is None:
            return None
        people = [u for u in self.accounts.users.all() if u.active]
        domains = company_domains(self.settings.allowed_email_domains, [u.email for u in people])
        to = [rep.email] if self._receives_recaps(rep, domains) else []
        if audience == "attendees":
            by_email = {u.email.lower(): u for u in people}
            for address in self._invited(stored):
                user = by_email.get(address)
                if user is not None and user.email not in to and self._receives_recaps(user, domains):
                    to.append(user.email)
        return recap_email(outbound(self.service, stored), rep.display_name, tuple(to), self.brand,
                           zone=self.zone_of(rep))           # with people's edits to the notes (notes_overlay)

    def zone_of(self, user: User | None) -> tzinfo:
        """A person's own zone (saved from their browser or chosen on Profile), else the worker's."""
        return person_zone(user, self.local_tz)

    def _weekly_people(self) -> list[User]:
        return [u for u in self.accounts.users.all() if u.active and self.log.preferences(u.id)["weekly"]]

    def _names(self) -> dict[int, str]:
        return {u.engine_user_id: u.display_name for u in self.accounts.users.all()}

    def _reports(self) -> list[StoredAnalysis]:
        """Every meeting report, with people's edits to its notes (notes_overlay), for the weekly emails."""
        return edited_all(self.service, self.service.store.all())

    def weekly_for(self, user: User, local_now: datetime, analyses: list, names: dict[int, str]) -> list[Email]:
        """One person's weekly emails for the week of `local_now`, their own local time (the key names that week)."""
        out = [rep_weekly(analyses, user.engine_user_id, user.display_name, (user.email,), self.brand, local_now,
                          self.followups.done_keys)]
        seen = self.privacy.analyses(user, analyses) if user.can("team.read") else []
        if user.can("team.read"):
            out.append(_for(manager_weekly(seen, names, (user.email,), self.brand, local_now), user.email))
        if user.can("users.manage"):
            out.append(_for(leadership_weekly(seen, (user.email,), self.brand, local_now), user.email))
        return out

    def weekly(self, local_now: datetime) -> list[Email]:
        """Everyone's weekly emails for the week of `local_now`."""
        analyses, names = self._reports(), self._names()
        return [e for user in self._weekly_people() for e in self.weekly_for(user, local_now, analyses, names)]

    def due_weekly(self, now: datetime) -> list[Email]:
        """The weekly emails due now: each person's from 09:00 on Monday in their own zone, for their local week."""
        local = [(u, now.astimezone(self.zone_of(u))) for u in self.accounts.users.all() if u.active]
        due = [(u, when) for u, when in local if when.weekday() == 0 and when.hour >= WEEKLY_HOUR
               and self.log.preferences(u.id)["weekly"]]
        if not due:
            return []
        analyses, names = self._reports(), self._names()
        return [e for user, when in due for e in self.weekly_for(user, when, analyses, names)]

    def _weekly_by_key(self, key: str, now: datetime) -> Email | None:
        analyses, names = self._reports(), self._names()
        for user in self._weekly_people():
            local = now.astimezone(self.zone_of(user))
            if week_of(local) in key:
                found = next((e for e in self.weekly_for(user, local, analyses, names) if e.key == key), None)
                if found is not None:
                    return found
        return None

    def email_for_key(self, key: str, now: datetime | None = None) -> Email | None:
        """Rebuild an email from its send key, for an admin's manual retry (weekly ones only in the recipient's
        current local week)."""
        now = now or datetime.now(timezone.utc)
        if key.startswith("recap:") and key[6:].isascii() and key[6:].isdigit():
            stored = self.service.store.get(int(key[6:]))
            return self.recap(stored, self.log.settings()["recap_audience"]) if stored else None
        return self._weekly_by_key(key, now) if key.startswith("weekly:") else None

    # ---- sending ---------------------------------------------------------------------------------
    def send(self, email: Email, to: list[str], sent_by: str, key: str | None = None, manual: bool = False,
             now: datetime | None = None) -> tuple[bool, str]:
        key = key or email.key
        good = [t for t in to if valid_address(t)]
        bad = [t for t in to if not valid_address(t)]
        if bad:                                       # one bad address never stops the others
            self.log.record(email.kind, key, bad, email.subject, sent_by, ok=False,
                            error="Not a usable email address: left out")
        if not good:
            return False, "There's nobody to send it to."
        refusal = self.log.reserve(key, email.kind, good, email.subject, sent_by, now, manual)
        if refusal:
            return False, REFUSALS[refusal]
        try:
            self.mailer.send(email, good)
        except MailUncertain as error:
            self.log.finish(key, False, str(error), now, uncertain=True)
            return False, str(error)
        except MailError as error:
            self.log.finish(key, False, str(error), now)
            return False, str(error)
        except Exception as error:                   # anything else: logged, retried later, never fatal
            log.warning("sending %s failed: %s", key, error.__class__.__name__)
            self.log.finish(key, False, f"Unexpected error ({error.__class__.__name__})", now)
            return False, "Something went wrong sending it; Dialo will try again."
        self.log.finish(key, True, now=now)
        return True, ""

    def _due_recaps(self, now: datetime) -> list[StoredAnalysis]:
        due = []
        for stored in self.service.store.all():
            when = stored.meeting.ended_at or stored.meeting.started_at
            if when is not None and timedelta(0) <= now - when <= RECAP_WITHIN:
                due.append(stored)
        return due

    def _try(self, build, now: datetime) -> int:
        if self.stopping.is_set():
            return 0
        heartbeat.progress("emails")                 # a pass of many emails is long, but not stalled
        try:
            email = build()
            if email is None or not email.to or self.log.already_sent(email.key):
                return 0
            return int(self.send(email, list(email.to), "automatic", now=now)[0])
        except Exception as error:                   # one bad meeting must not stop the pass
            log.warning("email pass skipped one email: %s", error.__class__.__name__)
            return 0

    def run_once(self, now: datetime | None = None) -> int:
        """One pass of automatic sending, by the one process holding the sender lease. Returns emails sent."""
        if self.mailer is None or not self.mailer.config.configured:
            return 0
        now = now or datetime.now(timezone.utc)
        with self._lock:
            if not self.log.acquire_lease(self.owner, LEASE, now):
                return 0
            settings, sent = self.log.settings(), 0
            if settings["auto_recaps"]:
                for stored in self._due_recaps(now):
                    sent += self._try(lambda s=stored: self.recap(s, settings["recap_audience"]), now)
            if settings["auto_prep"]:
                sent += self._send_prep(now, settings)
            sent += send_due_disclosures(self, now)          # recording notices to outside guests (when switched on)
            if settings["auto_weekly"]:
                for email in self._weekly_or_none(now):
                    sent += self._try(lambda e=email: e, now)
            return sent

    def _send_prep(self, now: datetime, settings: dict) -> int:
        people = [u for u in self.accounts.users.all() if u.active]
        domains = company_domains(self.settings.allowed_email_domains, [u.email for u in people])
        wanted = [u for u in people if is_external((u.email.lower(),), domains) is False
                  and self.log.preferences(u.id)["prep"]]
        try:
            due = self.prep.due(wanted, now, settings["prep_hours"], settings["prep_half_hour"])
        except Exception as error:
            log.warning("prep emails skipped: %s", error.__class__.__name__)
            return 0
        return sum(self._try(lambda d=item: self.prep.email(d.user, d.row, d.tag), now) for item in due)

    def _weekly_or_none(self, now: datetime) -> list[Email]:
        try:
            return self.due_weekly(now)
        except Exception as error:
            log.warning("weekly emails skipped: %s", error.__class__.__name__)
            return []

    def stop(self) -> None:
        self.stopping.set()
        self.log.release_lease(self.owner)


def _for(email: Email, recipient: str) -> Email:
    """One copy per person, so the log knows who already has this week's digest."""
    return Email(email.kind, f"{email.key}:{recipient.lower()}", email.to, email.subject, email.html, email.text)


def worker_loop(worker: EmailWorker, every_s: int, done: threading.Event) -> None:
    while not done.wait(every_s):
        heartbeat.beat("emails", every_s, stale_after_s=max(3 * every_s, 900))   # a pass may send many emails
        try:
            worker.run_once()
        except Exception as error:           # the loop must survive anything one pass hits
            log.warning("email pass failed: %s", error.__class__.__name__, exc_info=True)
