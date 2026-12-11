"""Evaluating deal warnings after each new analysis and once a day, and ringing the bell for new ones.

Warnings are read from the team's accounts with every private meeting left out, so a private meeting never warns
anyone and never shows as evidence. Each new warning (see `deal_alert_store`) goes to the account's owner (whoever
recorded its latest meeting) and, when it is high severity, to the managers (the admins when there is no manager).
Someone who doesn't read the team's meetings is told a warning as it shows from the meetings they may read (`told`),
so a notice never carries facts from a colleague's meeting they can't open, and isn't sent when it doesn't show there.
The bell links to the evidence meeting. Emails and Teams posts for the same warnings go out from `alert_delivery`.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import datetime, timezone

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.deal_alert_store import LAST_DAILY, AlertSettings, DealAlertStore, StoredWarning, load_settings
from dialo_intel.deal_alerts import DealWarning, account_warnings
from dialo_intel.log_redact import describe_error
from dialo_intel.models import StoredAnalysis
from dialo_intel.notes_overlay import edited_all
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.private_store import Privacy
from dialo_intel.service import DialoService
from dialo_intel.settings_store import SettingsStore
from dialo_intel.users import User
from dialo_intel.web_accounts import accounts_from

log = logging.getLogger("dialo.alerts")
KIND = "deal_risk"


def bell_text(warning: DealWarning) -> str:
    return f"{warning.account_name}: {warning.label}. {warning.detail}"


class DealAlerts:
    def __init__(self, service: DialoService, accounts: Accounts, settings: Settings, store: DealAlertStore,
                 config: SettingsStore, privacy: Privacy, bell: NotificationStore) -> None:
        self.service, self.accounts, self.settings = service, accounts, settings
        self.store, self.config, self.privacy, self.bell = store, config, privacy, bell
        self._lock = threading.Lock()              # analyses finish on several threads: one evaluation at a time
        self._read: dict[int | None, datetime] = {}                  # meeting id -> analysis time last evaluated
        self._told: dict[tuple[int, int], StoredWarning | None] = {}  # (warning id, person id) -> what they're told,
        self._told_lock = threading.Lock()                           # since the last evaluation

    def options(self) -> AlertSettings:
        return load_settings(self.config)

    def team_accounts(self, now: datetime, reports: list[StoredAnalysis]) -> list:
        """Every customer account in the team's reports minus every private meeting, with people's edits to the
        notes (as the Accounts pages show them)."""
        hidden = self.privacy.private.private_ids()
        analyses = edited_all(self.service, (s for s in reports if s.meeting.meeting_id not in hidden))
        return accounts_from(self.service, self.accounts, self.settings, analyses, now=now)

    def current(self, now: datetime, options: AlertSettings, reports: list[StoredAnalysis]) -> list[DealWarning]:
        return [w for account in self.team_accounts(now, reports)
                for w in account_warnings(account, now, options.quiet_days)]

    def active(self) -> list[StoredWarning]:
        return self.store.active()

    def evaluate(self, now: datetime | None = None) -> list[StoredWarning]:
        """Record what shows now: new warnings are notified, ones that no longer show are resolved. Returns the new."""
        now = now or datetime.now(timezone.utc)
        options = self.options()
        if not options.warnings:
            return []
        with self._lock:
            reports = self.service.store.all()
            found = self.current(now, options, reports)
            new = [row for row in (self.store.record(w, now) for w in found) if row is not None]
            self.store.resolve_except({w.key for w in found}, now)
            self._read = {s.meeting.meeting_id: s.analyzed_at for s in reports}
            with self._told_lock:
                self._told = {}
        for row in new:
            self.ring(row, now)
        return new

    # ---- who hears ---------------------------------------------------------------------------------------------
    def leaders(self) -> list[User]:
        people = [u for u in self.accounts.users.all() if u.active]
        return [u for u in people if u.role == "manager"] or [u for u in people if u.role == "admin"]

    def recipients(self, warning: DealWarning) -> list[User]:
        """The account's owner, plus the leaders for a high warning: active people, each once."""
        owner = self.accounts.users.by_engine_account(warning.owner_id) if warning.owner_id is not None else None
        chosen = [owner] if owner is not None and owner.active else []
        if warning.high:
            chosen += [u for u in self.leaders() if all(u.id != c.id for c in chosen)]
        return chosen

    def ring(self, warning: StoredWarning, now: datetime) -> None:
        for user in self.recipients(warning):
            told = self.told(user, warning, now)
            if told is not None:
                self.bell.add(user.id, KIND, bell_text(told), meeting_id=warning.meeting_id,
                              dedupe=f"{KIND}:{warning.id}:{user.id}", now=now)

    # ---- what each person is told ------------------------------------------------------------------------------
    def readable(self, user: User) -> list[StoredAnalysis]:
        """The reports this person may read by facts Dialo holds (`Privacy.participant`): their own recordings and
        colleagues' they were invited to or given, every private meeting left out, with people's edits to the notes.
        Being in a meeting through their own notetaker needs the engine and isn't counted, so a notice may say less
        than the account page, never more."""
        store, hidden = self.service.store, self.privacy.private.private_ids()
        own = store.all(owner_id=user.engine_user_id)
        invited = store.recorded_for_invitee(user.email, user.engine_user_id) if user.vouched else []
        others = {int(r["id"]) for r in invited if r.get("id") is not None} | set(
            self.privacy.grants.meetings_for(user.id))
        rows, mine = store.meeting_rows(others), {s.meeting.meeting_id for s in own}
        shared = [s for s in store.get_many(others).values() if s.meeting.meeting_id not in mine
                  and self.privacy.participant(user, s.meeting.meeting_id, s.meeting.owner_id,
                                               rows.get(s.meeting.meeting_id))]
        return edited_all(self.service, [s for s in own + shared if s.meeting.meeting_id not in hidden])

    def told(self, user: User, warning: StoredWarning, now: datetime) -> StoredWarning | None:
        """The warning as this person may hear it: as it stands for people who read the team's meetings; for anyone
        else, as it shows on the account built from the meetings they may read, or None when it doesn't show there.
        Worked out once per warning and person until the next evaluation (after each new analysis and once a day),
        which starts afresh: what is kept stays small and follows changes to what people may read."""
        if user.can("team.read"):
            return warning
        key, known = (warning.id, user.id), self._told
        if key in known:
            return known[key]
        found = self._as_seen_by(user, warning, now)
        with self._told_lock:
            self._told = {**self._told, key: found}
        return found

    def _as_seen_by(self, user: User, warning: StoredWarning, now: datetime) -> StoredWarning | None:
        quiet_days = self.options().quiet_days
        theirs = [a for a in accounts_from(self.service, self.accounts, self.settings, self.readable(user), now=now)
                  if a.domain == warning.domain]
        shown = [w for a in theirs for w in account_warnings(a, now, quiet_days) if w.key == warning.key]
        return (replace(warning, account_name=shown[0].account_name, detail=shown[0].detail,
                        question=shown[0].question) if shown else None)

    # ---- when it runs ------------------------------------------------------------------------------------------
    def after_analysis(self, meeting_id: int, _source=None, _lines=None) -> None:
        """A service listener: new notes may change an account's warnings. The meeting page calls the listeners on
        each view of a finished meeting too, so only notes the last evaluation didn't read start one; what time
        passing, edits to the notes and privacy changes do is picked up by the next evaluation (after another
        analysis, or the daily run). Never fails the analysis."""
        try:
            if self._unread(meeting_id):
                self.evaluate()
        except Exception as error:
            log.warning("deal warnings after meeting %s failed: %s", meeting_id, describe_error(error))

    def _unread(self, meeting_id: int) -> bool:
        """Whether this meeting has notes the last evaluation didn't read."""
        stored = self.service.store.get(meeting_id)
        return stored is not None and self._read.get(meeting_id) != stored.analyzed_at

    def daily(self, now: datetime | None = None) -> bool:
        """Evaluate once per (UTC) day, for the warnings that come with time passing; True when it ran."""
        now = now or datetime.now(timezone.utc)
        today = now.astimezone(timezone.utc).date().isoformat()
        if self.config.get(LAST_DAILY) == today:
            return False
        self.config.set(LAST_DAILY, today)
        self.evaluate(now)
        return True
