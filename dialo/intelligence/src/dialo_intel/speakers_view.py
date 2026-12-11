"""What the meeting page needs to name speakers: a chip per speaker label, suggestions from the invite and Dialo's
people, reading what someone typed as a person, and which speaker is the Dialo user who recorded the call."""
from __future__ import annotations

import re
from dataclasses import dataclass

from dialo_intel.analytics_view import rep_tokens, speaker_for
from dialo_intel.call_stats import speaker_colours
from dialo_intel.models import Line
from dialo_intel.speakers_store import Person, remembered_link

EMAIL = re.compile(r"[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+")
MAX_NAME = 100
MAX_TYPED = 200                  # what the naming box accepts (a name and an email address)


@dataclass(frozen=True)
class Guest:
    name: str
    email: str


@dataclass(frozen=True)
class Chip:
    label: str                   # the platform's label: what the form names
    shown: str                   # what the transcript shows now
    colour: int
    person: Person | None

    @property
    def value(self) -> str:
        """The naming box's starting text: the person as a suggestion reads, or empty."""
        if self.person is None:
            return ""
        return f"{self.person.name} <{self.person.email}>" if self.person.email else self.person.name


def guests(row: dict | None) -> list[Guest]:
    """The people on the meeting's invite who have an email."""
    found = []
    for person in ((row or {}).get("data") or {}).get("attendees") or []:
        email = str(person.get("email") or "").strip().lower() if isinstance(person, dict) else ""
        if "@" in email:
            found.append(Guest(" ".join(str(person.get("name") or "").split())[:MAX_NAME], email))
    return found


def suggestions(users, row: dict | None) -> list[str]:
    """'Name <email>' for every active Dialo user and everyone on the invite, each address once."""
    seen, out = set(), []
    people = [(u.display_name, u.email.lower()) for u in users if u.active] + [(g.name, g.email) for g in guests(row)]
    for name, email in people:
        if email not in seen:
            seen.add(email)
            out.append(f"{name} <{email}>" if name else email)
    return out


def _only(found: list):
    return found[0] if len(found) == 1 else None


def _by_email(email: str, name: str, users, row) -> Person:
    user = next((u for u in users if u.active and u.email.lower() == email), None)
    if user is not None:
        return Person(user.display_name, user.id, user.email.lower())
    guest = next((g for g in guests(row) if g.email == email), None)
    return Person(name or (guest.name if guest else "") or email.split("@")[0], None, email)


def person_from_input(text: str, users, row: dict | None) -> Person | None:
    """What someone typed into the naming box, as a person: an email (or "Name <email>") is that Dialo user or that
    invitee; a name that is exactly one Dialo user's or one invitee's is them; anything else is a typed name."""
    typed = " ".join((text or "").split())[:MAX_TYPED]
    found = EMAIL.search(typed)
    name = " ".join(EMAIL.sub(" ", typed).replace("<", " ").replace(">", " ").split())[:MAX_NAME]
    if found:
        return _by_email(found.group(0).lower(), name, users, row)
    if not name:
        return None
    user = _only([u for u in users if u.active and u.display_name.lower() == name.lower()])
    if user is not None:
        return Person(user.display_name, user.id, user.email.lower())
    guest = _only([g for g in guests(row) if g.name.lower() == name.lower()])
    return Person(guest.name, None, guest.email) if guest else Person(name)


def owner_speaker(owner, names: dict[str, Person], shown: list[str]) -> str | None:
    """Which speaker is the Dialo user who recorded the call: the one named as them, else (when nobody was) the one
    whose name matches theirs and isn't named as someone else."""
    if owner is None:
        return None
    linked = next((p.name for p in names.values() if p.user_id == owner.id), None)
    if linked in shown:
        return linked
    others = {p.name for p in names.values() if p.user_id is not None and p.user_id != owner.id}
    return speaker_for(rep_tokens(owner.name, owner.email), [s for s in shown if s not in others])


def _owner(accounts, row: dict, user):
    owner_id = row.get("user_id")
    return user if owner_id in (None, user.engine_user_id) else accounts.users.by_engine_account(owner_id)


def speaker_page(service, accounts, row: dict, lines: list[Line], user) -> dict:
    """The meeting page's speaker chips and naming suggestions, and the owner's speaker for the talk stats.
    `lines` already carry people's names (DialoService.transcript applies them)."""
    store = getattr(service, "speaker_names", None)
    shown, owner = list(dict.fromkeys(line.speaker for line in lines)), _owner(accounts, row, user)
    if store is None or row.get("id") is None:
        return {"speaker_chips": [], "speaker_people": [], "owner_speaker": owner_speaker(owner, {}, shown)}
    meeting_id = int(row["id"])
    names, colours = store.names(meeting_id, remembered_link(service, meeting_id)), speaker_colours(lines)
    chips = []
    for label in store.labels(meeting_id) or tuple(shown):
        person = names.get(label)
        name = person.name if person else label
        chips.append(Chip(label, name, colours.get(name, 0), person))
    return {"speaker_chips": chips, "speaker_people": suggestions(accounts.users.all(), row),
            "owner_speaker": owner_speaker(owner, names, shown)}
