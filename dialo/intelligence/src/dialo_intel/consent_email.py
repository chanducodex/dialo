"""The recording notice by email: the disclosure each outside guest gets about an hour before a recorded call, and
the notice section of the rep's own prep email.

A disclosure goes only when an admin switched it on (Recording policy page), to guests outside the company, for
calendar meetings Dialo will record (armed and not excluded by the policy). Each is claimed in the email log under
`disclose:<row>:<start>:<address>` before it is sent, so a guest never gets the same notice twice, however many
passes or processes see the meeting; a guest on several colleagues' copies of the invite gets it through the first.

An invite with more than `MAX_GUESTS` outside guests gets no disclosures: the company mailbox doesn't write to a list
that long, so the owner is told once to say the notice at the start instead.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from dialo_intel.consent import ConsentStore, Notice
from dialo_intel.email_layout import Frame, Section, layout, plain
from dialo_intel.mail_common import valid_address
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.notify import Email
from dialo_intel.policy_store import policy_at
from dialo_intel.prep_emails import when_text
from dialo_intel.recording_plan import Planned, company_domains, is_external, planned_from_row
from dialo_intel.user_tz import person_zone

log = logging.getLogger("dialo.email")
KIND = "disclosure"
SEND_BEFORE = timedelta(minutes=60)        # the notice goes out within the hour before the call...
TOO_LATE = timedelta(minutes=5)            # ...but not in the last minutes, when the guest can't act on it
OPT_OUT_LABEL = "Please don't record me"
SENT_NOTICE = "sent a recording notice"   # the audit row for each guest's notice (whom, and the meeting's id)
WHY_YOU_GOT_IT = "You got this because you're invited to this call."    # guests have no Dialo email settings
MAX_GUESTS = 25                            # an invite with more outside guests gets no notice emails at all
TOO_MANY = (f"This meeting has more than {MAX_GUESTS} outside guests, so they won't get the recording notice by "
            "email. Tell them at the start of the call.")


def disclosure_email(notice: Notice, *, key: str, guest: str, host_name: str, when: str, opt_out_url: str,
                     bot_name: str) -> Email:
    """The notice for one guest: who records, when, what the notice says, and the one-click opt-out."""
    heading = "This call will be recorded"
    intro = f"{host_name} uses {bot_name} to record and transcribe your call on {when}."
    sections = [Section("About the recording", paragraphs=[notice.text])]
    if notice.contact:
        sections.append(Section("Privacy questions", paragraphs=[f"Write to {notice.contact}."]))
    sections.append(Section("Rather not be recorded?", paragraphs=[
        f"Use the button below before the call and {bot_name} won't join. You can also say so at the start."]))
    frame = Frame(band="Recording notice", meta=((when, ""),), buttons=((OPT_OUT_LABEL, opt_out_url),),
                  footer=((WHY_YOU_GOT_IT, ""),))
    return Email(KIND, key, (guest,), f"Recording notice for your call on {when}",
                 layout(heading, intro, sections, frame=frame), plain(heading, intro, sections, frame=frame),
                 from_name=f"{host_name} via Dialo")


def _due(item: Planned, now: datetime) -> bool:
    return item.at is not None and TOO_LATE < item.at - now <= SEND_BEFORE


def _guests(item: Planned, domains: frozenset[str]) -> list[str]:
    """The invite's outside guests with a usable address, each once."""
    return list(dict.fromkeys(g for g in item.attendees if is_external((g,), domains) and valid_address(g)))


def _too_many(worker, user, item: Planned, count: int) -> None:
    """Tell the owner, once per occurrence, that this meeting's guests get no notice email; log it the same once."""
    bell = NotificationStore(worker.settings.data_dir / "dialo.db")
    if bell.add(user.id, "notetaker", TOO_MANY, meeting_id=item.row_id,
                dedupe=f"disclose-capped:{item.row_id}:{item.at:%Y%m%dT%H%M}"):
        log.warning("recording notices not emailed for meeting %s: %s outside guests, more than %s",
                    item.row_id, count, MAX_GUESTS)


def _for_meeting(worker, store: ConsentStore, notice: Notice, policy, user, row: dict, domains, now) -> int:
    item = planned_from_row(row, user.id)
    if not item.native_id or not item.armed or not _due(item, now) or policy.excludes(item):
        return 0
    guests = _guests(item, domains)
    if len(guests) > MAX_GUESTS:
        _too_many(worker, user, item, len(guests))
        return 0
    when = when_text(item.at, person_zone(user, worker.local_tz))
    sent = 0
    for guest in guests:
        if store.told_elsewhere(row_id=item.row_id, platform=item.platform, native_id=item.native_id, at=item.at,
                                email=guest):
            continue                                 # one notice per guest, however many colleagues are invited
        found = store.disclose(row_id=item.row_id, owner_id=user.id, platform=item.platform,
                               native_id=item.native_id, at=item.at, email=guest)
        key = f"disclose:{item.row_id}:{item.at:%Y%m%dT%H%M}:{guest}"
        build = (lambda f=found, k=key, g=guest: disclosure_email(
            notice, key=k, guest=g, host_name=user.display_name, when=when, bot_name=worker.settings.bot_name,
            opt_out_url=worker.brand.url(f"/optout/{store.token(f.id)}")))
        if worker._try(build, now):
            sent += 1
            worker.accounts.users.log("Dialo", SENT_NOTICE, guest, "email", meeting_id=item.row_id)
    return sent


def send_due_disclosures(worker, now: datetime) -> int:
    """One pass of disclosure emails for the email worker (which holds the sender lease). Returns how many went;
    a failure is logged and never stops the worker's other emails."""
    try:
        store = ConsentStore.at(worker.settings.data_dir)
        notice = store.notice()
        return _send_all(worker, store, notice, now) if notice.disclose and notice.active else 0
    except Exception as error:
        log.warning("recording notices skipped: %s", error.__class__.__name__)
        return 0


def _send_all(worker, store: ConsentStore, notice: Notice, now: datetime) -> int:
    people = [u for u in worker.accounts.users.all() if u.active]
    domains = company_domains(worker.settings.allowed_email_domains, [u.email for u in people])
    policy, sent = policy_at(worker.settings.data_dir), 0
    for user in (u for u in people if u.engine_key):
        try:
            rows = worker.prep.upcoming(user)
            sent += sum(_for_meeting(worker, store, notice, policy, user, row, domains, now) for row in rows)
        except Exception as error:                   # one person's calendar must not stop everyone's notices
            log.warning("recording notices skipped for account %s: %s", user.id, error.__class__.__name__)
    return sent
