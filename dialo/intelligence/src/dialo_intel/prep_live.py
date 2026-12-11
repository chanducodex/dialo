"""What the prep email adds to get the call itself ready: the agenda the organiser wrote in the invite, and, for a
Teams call the company doesn't host (or can't tell), a reminder to admit the notetaker. Teams joins are guest joins,
and Teams holds unregistered notetakers in its lobby under "Suspected threats" by default; the engine gives up after
15 minutes. Pure."""
from __future__ import annotations

from dialo_intel.agenda import host_outside, invite_agenda
from dialo_intel.email_layout import Section
from dialo_intel.meeting_view import LOBBY_WAIT_MIN

ADMIT = ("{bot} joins Teams as a guest, and Teams may hold it in the lobby under Suspected threats. Admit it when it "
         "arrives, or ask the host to: it leaves after {wait} minutes.")


def call_sections(row: dict, own_domains: frozenset[str], own_tenant: str, bot_name: str) -> tuple[Section, ...]:
    """The invite's agenda, and the admit reminder for a Teams call another company may host."""
    found = []
    agenda = invite_agenda(row)
    if agenda:
        found.append(Section("📋 Agenda from the invite", items=list(agenda)))
    if str(row.get("platform") or "").lower() == "teams" and host_outside(row, own_domains, own_tenant) is not False:
        found.append(Section("🚪 Admit the notetaker", paragraphs=[ADMIT.format(bot=bot_name, wait=LOBBY_WAIT_MIN)]))
    return tuple(found)
