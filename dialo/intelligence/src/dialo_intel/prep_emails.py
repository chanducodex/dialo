"""Pre-meeting notes: an email before each upcoming meeting with people from outside the company.

It goes to the person whose calendar has the meeting, 24 hours before by default (and, if the admin wants,
again 30 minutes before), with what Dialo knows about the customer: the last meeting, open action items,
MEDDICC gaps with questions to ask, risks and a suggested agenda (the Accounts prep brief). It is never
empty: a first meeting gets a discovery agenda. It also carries the invite's own agenda and, for a Teams call
another company may host, a reminder to admit the notetaker from the lobby (`prep_live`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from dialo_intel.accounts import Accounts
from dialo_intel.account_prep import Prep, prep_brief
from dialo_intel.accounts_view import MeetingFact, build_accounts, own_domains
from dialo_intel.config import Settings
from dialo_intel.consent import ConsentStore, notice_sections
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.notes_overlay import edited_all
from dialo_intel.notify import Brand, Email, prep_email
from dialo_intel.prep_live import call_sections
from dialo_intel.private_store import Privacy
from dialo_intel.service import DialoService
from dialo_intel.sharing import invited
from dialo_intel.store import meeting_key
from dialo_intel.user_tz import person_zone
from dialo_intel.users import User

HALF_HOUR = timedelta(minutes=30)
UPCOMING = ("scheduled", "idle")


@dataclass(frozen=True)
class DuePrep:
    user: User
    row: dict
    tag: str                      # "24h" (or the admin's lead time) or "30m"


def when_text(at: datetime | None, tz: tzinfo | None) -> str:
    """'31 Dec, 2025 · 1:30 PM UTC+05:30', in this machine's (or the given) time zone."""
    if at is None:
        return "Time not set"
    local = at.astimezone(tz) if tz else at.astimezone()
    offset = local.utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    zone = "UTC" if minutes == 0 else f"UTC{'+' if minutes > 0 else '-'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.day} {local:%b}, {local:%Y} · {hour}:{local:%M} {local:%p} {zone}"


def join_url(row: dict) -> str:
    url = str(row.get("constructed_meeting_url") or (row.get("data") or {}).get("constructed_meeting_url") or "")
    return url if url.startswith("https://") else ""


class PrepEmails:
    def __init__(self, service: DialoService, accounts: Accounts, settings: Settings, brand: Brand,
                 tz: tzinfo | None = None) -> None:
        self.service, self.accounts, self.settings, self.brand, self.tz = service, accounts, settings, brand, tz
        self.privacy = Privacy.at(settings.data_dir, service.store)

    def _own(self) -> frozenset[str]:
        return own_domains(self.settings.allowed_email_domains, [u.email for u in self.accounts.users.all()])

    def brief(self, user: User, row: dict) -> Prep:
        """The Accounts prep brief, from the meetings this person may read."""
        analyses = edited_all(self.service, self.service.store.all())     # with people's edits to the notes
        rows = self.service.store.meeting_rows([s.meeting.meeting_id for s in analyses if s.meeting.meeting_id])
        if user.can("team.read"):                     # the team's, minus other people's private meetings
            analyses = self.privacy.analyses(user, analyses)
        else:
            analyses = [s for s in analyses if s.meeting.owner_id == user.engine_user_id
                        or (user.vouched and invited(rows.get(s.meeting.meeting_id) or {}, user.email))]
        deals = self.service.store.deal_ids(analyses)
        facts = [MeetingFact(stored=s, row=rows.get(s.meeting.meeting_id), deal_id=deals.get(meeting_key(s)))
                 for s in analyses]
        names = {u.engine_user_id: u.display_name for u in self.accounts.users.all()}
        return prep_brief(row, build_accounts(facts, self._own(), names), self._own())

    def email(self, user: User, row: dict, tag: str) -> Email | None:
        """The prep email for one upcoming meeting; None for an internal one."""
        brief = self.brief(user, row)
        if brief.internal:
            return None
        at = parse_time((row.get("data") or {}).get("scheduled_at") or row.get("start_time"))
        stamp = at.strftime("%Y%m%dT%H%M") if at else "unscheduled"
        when = when_text(at, person_zone(user, self.tz))            # the reader's own time zone
        notice = notice_sections(ConsentStore.at(self.settings.data_dir).notice(), self.settings.bot_name)
        ready = call_sections(row, self._own(), self.settings.ms_tenant_id, self.settings.bot_name)
        return prep_email(brief, int(row["id"]), when, join_url(row), (user.email,), self.brand,
                          key=f"prep:{int(row['id'])}:{stamp}:{tag}",
                          extra=(*ready, *notice))     # the invite's agenda, the admit reminder, the recording notice

    def upcoming(self, user: User) -> list[dict]:
        try:
            rows = self.accounts.engine_for(user).planned_meetings()
        except EngineError:
            return []
        return [r for r in rows if (r.get("status") or "").lower() in UPCOMING and r.get("id") is not None]

    def due(self, users: list[User], now: datetime, lead_hours: int, half_hour: bool) -> list[DuePrep]:
        """Upcoming meetings inside a send window: the lead time, and (if chosen) the last half hour."""
        lead, found = timedelta(hours=lead_hours), []
        for user in users:
            for row in self.upcoming(user):
                at = parse_time((row.get("data") or {}).get("scheduled_at"))
                if at is None:
                    continue
                left = at - now
                if half_hour and timedelta(0) < left <= HALF_HOUR:
                    found.append(DuePrep(user, row, "30m"))
                elif (HALF_HOUR if half_hour else timedelta(0)) < left <= lead:
                    found.append(DuePrep(user, row, f"{lead_hours}h"))
        return found
