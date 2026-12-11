"""The customer follow-up the rep sends from their own mail app: who it goes to, the 'Open in email' link and the
text 'Copy subject and body' puts on the clipboard. Dialo never emails a customer itself.

Recipients are the meeting invite's organiser and guests outside the company's own domains (and their subdomains),
minus anyone who declined. A mailto: link longer than MAILTO_MAX is left out, because mail apps cut long links: the page offers
Copy instead.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from dialo_intel.accounts_view import domain_of
from dialo_intel.followup_store import FollowUpMark
from dialo_intel.mail_common import valid_address
from dialo_intel.notes_overlay_store import Edit

MAILTO_MAX = 2000
MAX_RECIPIENTS = 20


def _inside(domain: str, own: frozenset[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in own)


def _declined(guest: dict) -> bool:
    answer = guest.get("partstat") or guest.get("response_status") or ""
    return str(answer).strip().lower() == "declined"


def external_invitees(attendees, own: frozenset[str], organizer: str = "") -> tuple[str, ...]:
    """The invite's customer addresses, lower case: the organiser first when they are on the customer's side (a
    customer's invite often lists its host only as the organiser), then the guests in invite order. `attendees` are
    the engine's invite entries ({email, partstat}) or the meeting page's ({email, response_status})."""
    found: list[str] = []
    for guest in ({"email": organizer}, *(attendees or ())):
        if not isinstance(guest, dict) or _declined(guest):
            continue
        address = str(guest.get("email") or "").strip().lower()
        domain = domain_of(address)
        if valid_address(address) and domain and not _inside(domain, own) and address not in found:
            found.append(address)
    return tuple(found[:MAX_RECIPIENTS])


def mailto(to, subject: str, body: str) -> str | None:
    """A mailto: link with the recipients, subject and body (line breaks as CRLF), or None when it is too long for
    mail apps to open reliably."""
    recipients = ",".join(quote(address, safe="@+") for address in to)
    text = (body or "").replace("\r\n", "\n").replace("\n", "\r\n")
    link = f"mailto:{recipients}?subject={quote(subject or '', safe='')}&body={quote(text, safe='')}"
    return link if len(link) <= MAILTO_MAX else None


def copy_text(subject: str, body: str) -> str:
    return f"Subject: {subject}\n\n{body}"


@dataclass(frozen=True)
class FollowUpDraft:
    meeting_id: int
    subject: str
    body: str
    edit: Edit | None              # who edited Claude's draft, if anyone did
    to: tuple[str, ...]
    mark: FollowUpMark | None      # marked as sent or dismissed
    marked_by: str = ""

    @property
    def mailto(self) -> str | None:
        return mailto(self.to, self.subject, self.body)

    @property
    def to_param(self) -> str:
        """The recipients as they appear in the link (followup.js rebuilds it as the boxes change)."""
        return ",".join(quote(address, safe="@+") for address in self.to)

    @property
    def copy(self) -> str:
        return copy_text(self.subject, self.body)
