"""Who each transcript speaker is: a per-meeting mapping from the label the platform gave a speaker ("Unknown
speaker", "Guest 3", a phone number) to a person: a Dialo user, someone on the invite (their email), or a name
someone typed. Mapping is by label only: Dialo never builds voiceprints.

A name confirmed on one run of a meeting link is reused for the link's other runs recorded by the same account,
until a run is given its own. Names confirmed on a private run stay with that run: a private meeting is only for
the people who were part of it. Deleting a run deletes the names confirmed on it, for the link as well. The mapping is applied wherever a transcript is read (`named_transcript`, called by
DialoService.transcript), so the meeting page, talk stats, downloads, Dialo AI and re-analysis all use one name.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dialo_intel.db import connect
from dialo_intel.models import Line
from dialo_intel.transcript import rename_speakers

SCHEMA = """
CREATE TABLE IF NOT EXISTS speaker_names (
    meeting_id INTEGER NOT NULL, label TEXT NOT NULL, name TEXT NOT NULL, user_id INTEGER, email TEXT,
    set_by INTEGER NOT NULL, set_at TEXT NOT NULL, PRIMARY KEY (meeting_id, label));
CREATE TABLE IF NOT EXISTS link_speaker_names (
    owner_id INTEGER NOT NULL, platform TEXT NOT NULL, native_id TEXT NOT NULL, label TEXT NOT NULL,
    name TEXT NOT NULL, user_id INTEGER, email TEXT, set_at TEXT NOT NULL, from_meeting INTEGER,
    PRIMARY KEY (owner_id, platform, native_id, label));
"""
LINK_COLUMNS = "owner_id, platform, native_id, label, name, user_id, email, set_at, from_meeting"
LABELS_KEPT = 256                # meetings whose speaker labels are remembered for the naming chips
IN_BATCH = 500


@dataclass(frozen=True)
class Person:
    name: str
    user_id: int | None = None   # a Dialo user
    email: str | None = None     # someone on the invite, or an address typed in
    reused: bool = False         # carried over from an earlier run of the same meeting link


@dataclass(frozen=True)
class Link:
    """One account's meeting link: later runs of it reuse the names confirmed on earlier ones."""
    owner_id: int
    platform: str
    native_id: str


def link_of(row: dict | None) -> Link | None:
    """The link of an engine meeting row (None when it has no owner, platform or meeting id)."""
    if not row:
        return None
    owner, platform = row.get("user_id"), (row.get("platform") or "").lower()
    native = str(row.get("native_meeting_id") or "")
    return Link(owner, platform, native) if isinstance(owner, int) and platform and native else None


def link_of_ref(ref) -> Link | None:
    """The link of a stored analysis's MeetingRef."""
    if ref.owner_id is None or not ref.platform or not ref.native_id:
        return None
    return Link(int(ref.owner_id), ref.platform.lower(), str(ref.native_id))


class SpeakersStore:
    def __init__(self, path: Path, private_ids: Callable[[], frozenset[int]] = lambda: frozenset()) -> None:
        """`private_ids`: the meetings marked private (PrivateStore.private_ids), whose names stay with them."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        self._private_ids = private_ids
        self._labels: OrderedDict[int, tuple[str, ...]] = OrderedDict()
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    @staticmethod
    def _shareable(rows: list[tuple], meeting_id: int, locked: frozenset[int]) -> list[tuple]:
        """Link rows (their last column the run they were named on) that may reach `meeting_id`: any but those
        named on another run that is private (`locked`)."""
        return [r for r in rows if r[-1] is None or int(r[-1]) == int(meeting_id) or int(r[-1]) not in locked]

    def names(self, meeting_id: int, link: Link | None = None) -> dict[str, Person]:
        """Label -> person for one meeting: its own names, else the ones confirmed on its link."""
        found = {}
        if link is not None:
            rows = self._rows("SELECT label, name, user_id, email, from_meeting FROM link_speaker_names "
                              "WHERE owner_id = ? AND platform = ? AND native_id = ?",
                              (link.owner_id, link.platform, link.native_id))
            locked = self._private_ids() if rows else frozenset()
            found = {label: Person(name, user_id, email, reused=True)
                     for label, name, user_id, email, _from in self._shareable(rows, meeting_id, locked)}
        own = self._rows("SELECT label, name, user_id, email FROM speaker_names WHERE meeting_id = ?",
                         (int(meeting_id),))
        return {**found, **{label: Person(name, user_id, email) for label, name, user_id, email in own}}

    def set_name(self, meeting_id: int, label: str, person: Person, *, by_user_id: int, link: Link | None,
                 now: datetime | None = None) -> None:
        """Name one speaker of one meeting, and confirm it for later runs of the meeting's link."""
        at = (now or datetime.now(timezone.utc)).isoformat()
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO speaker_names VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (int(meeting_id), label, person.name, person.user_id, person.email, int(by_user_id), at))
            if link is not None:
                self._db.execute(f"INSERT OR REPLACE INTO link_speaker_names ({LINK_COLUMNS}) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                 (link.owner_id, link.platform, link.native_id, label, person.name, person.user_id,
                                  person.email, at, int(meeting_id)))

    def clear(self, meeting_id: int, label: str, link: Link | None) -> None:
        """Back to the platform's label, for this meeting and for later runs of its link."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM speaker_names WHERE meeting_id = ? AND label = ?", (int(meeting_id), label))
            if link is not None:
                self._db.execute("DELETE FROM link_speaker_names WHERE owner_id = ? AND platform = ? AND native_id = ? "
                                 "AND label = ?", (link.owner_id, link.platform, link.native_id, label))

    def note_labels(self, meeting_id: int, lines: list[Line]) -> None:
        """Keep the transcript's speaker labels (in order of first appearance) for the naming chips."""
        labels = tuple(dict.fromkeys(line.speaker for line in lines))
        with self._lock:
            self._labels[int(meeting_id)] = labels
            self._labels.move_to_end(int(meeting_id))
            while len(self._labels) > LABELS_KEPT:
                self._labels.popitem(last=False)

    def apply(self, meeting_id: int, lines: list[Line], link: Link | None) -> list[Line]:
        """The lines with people's names for their labels (the labels are kept for the naming chips)."""
        self.note_labels(meeting_id, lines)
        return rename_speakers(lines, {label: p.name for label, p in self.names(meeting_id, link).items()})

    def labels(self, meeting_id: int) -> tuple[str, ...]:
        """The speaker labels of the meeting's transcript as last read, in order of first appearance."""
        with self._lock:
            return self._labels.get(int(meeting_id), ())

    def _own_by_meeting(self, meeting_ids: list[int]) -> dict[int, dict[str, tuple[int | None, str]]]:
        found: dict[int, dict[str, tuple[int | None, str]]] = {}
        for start in range(0, len(meeting_ids), IN_BATCH):
            part = meeting_ids[start:start + IN_BATCH]
            for meeting_id, label, name, user_id in self._rows(
                    "SELECT meeting_id, label, name, user_id FROM speaker_names WHERE meeting_id IN "
                    f"({', '.join('?' * len(part))})", tuple(part)):
                found.setdefault(meeting_id, {})[label] = (user_id, name)
        return found

    def _by_link(self) -> dict[Link, list[tuple]]:
        """Every link's confirmed names: (label, user_id, name, the run they were named on)."""
        found: dict[Link, list[tuple]] = {}
        for owner, platform, native, label, name, user_id, source in self._rows(
                "SELECT owner_id, platform, native_id, label, name, user_id, from_meeting FROM link_speaker_names"):
            found.setdefault(Link(owner, platform, native), []).append((label, user_id, name, source))
        return found

    def linked_users(self, refs) -> dict[int, dict[int, str]]:
        """For each meeting (stored analyses' MeetingRefs): Dialo user id -> the name their speaker is shown as.
        Read in a few queries, however many meetings."""
        refs = [r for r in refs if r.meeting_id is not None]
        own, links, out = self._own_by_meeting(sorted({int(r.meeting_id) for r in refs})), self._by_link(), {}
        locked = self._private_ids() if links else frozenset()
        for ref in refs:
            shared = {label: (user_id, name) for label, user_id, name, _from
                      in self._shareable(links.get(link_of_ref(ref), []), int(ref.meeting_id), locked)}
            merged = {**shared, **own.get(int(ref.meeting_id), {})}
            people = {user_id: name for user_id, name in merged.values() if user_id is not None}
            if people:
                out[int(ref.meeting_id)] = people
        return out

    def forget_meeting(self, meeting_id: int) -> None:
        """A deleted meeting's names go with it, the ones confirmed on it for its link too: the link's other runs show
        the platform's labels again unless they were named themselves."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM speaker_names WHERE meeting_id = ?", (int(meeting_id),))
            self._db.execute("DELETE FROM link_speaker_names WHERE from_meeting = ?", (int(meeting_id),))
            self._labels.pop(int(meeting_id), None)


def remembered_link(service, meeting_id: int) -> Link | None:
    """The link of a meeting Dialo has remembered (the meetings list and the background pass keep every account's)."""
    return link_of(service.store.meeting_rows([meeting_id]).get(int(meeting_id)))


def named_transcript(service, meeting_id: int, result: tuple[str, list[Line]],
                     settled: bool = True) -> tuple[str, list[Line]]:
    """A transcript with people's names for its speakers, when the app keeps speaker names (service.speaker_names).
    Names apply once the meeting has settled: while it is live, the page's real-time stream carries the platform's
    labels and matches lines already shown by speaker, so the page keeps the labels until the call is over."""
    store = getattr(service, "speaker_names", None)
    source, lines = result
    if store is None or not lines:
        return result
    if not settled:
        store.note_labels(meeting_id, lines)
        return result
    return source, store.apply(meeting_id, lines, remembered_link(service, meeting_id))
