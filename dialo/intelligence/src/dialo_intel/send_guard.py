"""Sending the notetaker without surprises.

* One notetaker per meeting across the team: when a colleague's notetaker is already in the call, Dialo asks before
  sending a second one (customers shouldn't see two). The check is quick and bounded: the colleagues likeliest to be
  in that meeting are asked first, then everyone else at once, and an engine that doesn't answer in time never holds
  a send up. The colleague is named only to people who may open their meeting.
* Your own notetaker already there: you're taken to it instead of getting an error.
* A start that got stuck (the engine still says "requested" minutes later, and refuses every new send to that
  meeting until it gives up on it about 16 minutes later) is cleared, and a fresh notetaker goes in as soon as the
  engine has let go of the old one. If that can't happen, the person is told why."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel.accounts import Accounts
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.meeting_link import parse_meeting_url
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.sharing import meeting_time

log = logging.getLogger("dialo.send")
STUCK_AFTER_S = 120          # a healthy start leaves "requested" within seconds
RESEND_WAIT_S = 180          # how long to wait for the engine to let go of a cleared start
RESEND_POLL_S = 5
UNFINISHED = frozenset({"requested", "joining", "awaiting_admission", "active", "needs_help", "stopping"})
TERMINAL = frozenset({"completed", "failed"})
CHECK_DEADLINE_S = 3.0       # the longest a send waits to learn whether a colleague's notetaker is in the meeting
CALL_TIMEOUT_S = 1.5         # the longest one round of colleague checks is waited for
LIKELY_WITHIN = timedelta(hours=12)   # a colleague's row for the meeting this close to now: ask them first
# Shared by every send, so an engine that hangs ties up at most these threads (until its own HTTP timeout)
_CHECKS = ThreadPoolExecutor(max_workers=16, thread_name_prefix="dialo-colleague-check")


@dataclass(frozen=True)
class Colleague:
    """Whose notetaker is in the meeting (None: not to be named to this person) and that meeting's row id."""
    name: str | None
    meeting_id: int | None


def colleague_in(accounts: Accounts, me, platform: str, native_id: str, *, store=None, now: datetime | None = None,
                 deadline_s: float | None = None) -> Colleague | None:
    """A colleague whose notetaker is in that meeting right now, if any.

    Colleagues with a recent row for this meeting in Dialo's own store are asked first; then everyone else, all at
    once. The whole check takes at most `deadline_s` (CHECK_DEADLINE_S), each round at most CALL_TIMEOUT_S: an engine
    that doesn't answer in time means "can't tell", and the send goes ahead. A colleague found is remembered in the
    store as that meeting's owner, so the access check can find their meeting."""
    others = [u for u in accounts.users.all() if u.id != me.id and u.active and u.engine_key]
    likely = (_likely_owners(store, me, platform, native_id, now or datetime.now(timezone.utc))
              if store is not None else frozenset())
    deadline = time.monotonic() + (CHECK_DEADLINE_S if deadline_s is None else deadline_s)
    first = [u for u in others if u.engine_user_id in likely]
    for group in (first, [u for u in others if u.engine_user_id not in likely]):
        found = _first_in(accounts, group, platform, native_id, deadline)
        if found is not None:
            owner, bot = found
            if store is not None:
                _remember(store, owner, bot)
            return Colleague(owner.display_name, _row_id(bot))
    return None


def ask_before_sending(accounts: Accounts, store, sender, viewer, url: str,
                       can_read: Callable[[object, int], bool]) -> Colleague | None:
    """The colleague's notetaker to ask `viewer` about before `sender`'s goes to `url`, if one is in that meeting.
    It is named only when `viewer` may open the colleague's meeting; otherwise it is just "a colleague's"."""
    parsed = parse_meeting_url(url)
    found = colleague_in(accounts, sender, *parsed, store=store) if parsed else None
    if found is None:
        return None
    if found.meeting_id is not None and can_read(viewer, found.meeting_id):
        return found
    return Colleague(None, None)


def _likely_owners(store, me, platform: str, native_id: str, now: datetime) -> frozenset[int]:
    """Engine accounts with a row for this meeting in Dialo's store that is unfinished or close to now."""
    rows = store.recorded_by_others(platform, native_id, me.engine_user_id)
    return frozenset(row["user_id"] for row in rows if isinstance(row.get("user_id"), int) and _recent(row, now))


def _recent(row: dict, now: datetime) -> bool:
    if (row.get("status") or "").lower() in UNFINISHED:
        return True
    when = meeting_time(row)
    return when is not None and abs(now - when) <= LIKELY_WITHIN


def _first_in(accounts: Accounts, people: list, platform: str, native_id: str,
              deadline: float) -> tuple[object, dict] | None:
    """(colleague, their running bot row) for the first of `people` whose notetaker is in the meeting, asking them all
    at once; None when none is, or not before the round's time is up."""
    if not people:
        return None
    until = min(deadline, time.monotonic() + CALL_TIMEOUT_S)
    asked = {_CHECKS.submit(_running, accounts.engine_for(person)): person for person in people}
    pending = set(asked)
    try:
        while pending:
            left = until - time.monotonic()
            if left <= 0:
                log.warning("colleague check: %d engine call(s) didn't answer in time; sending anyway", len(pending))
                return None
            done, pending = wait(pending, timeout=left, return_when=FIRST_COMPLETED)
            for future in done:
                bot = _match(future.result(), platform, native_id)
                if bot is not None:
                    return asked[future], bot
        return None
    finally:
        for future in pending:
            future.cancel()                                 # not started yet: never asked


def _running(engine) -> list:
    try:
        return list(engine.running_bots(timeout=CALL_TIMEOUT_S))    # a slow engine is cut off at the socket
    except EngineError as error:
        log.info("colleague check: can't tell (%s)", error)
    except Exception:                                       # can't tell: a check must never block or break a send
        log.warning("colleague check failed", exc_info=True)
    return []


def _match(running: list, platform: str, native_id: str) -> dict | None:
    return next((bot for bot in running if isinstance(bot, dict) and bot.get("platform") == platform
                 and str(bot.get("native_meeting_id") or "") == native_id), None)


def _row_id(bot: dict) -> int | None:
    """The engine's meeting row id of a running notetaker (/bots/status rows are meeting rows: `id`)."""
    try:
        return int(bot["id"])
    except (KeyError, TypeError, ValueError):
        return None


def _remember(store, owner, bot: dict) -> None:
    row_id = _row_id(bot)
    if row_id is not None and store.meeting_owner(row_id) is None:
        store.remember_meetings([{**bot, "id": row_id, "user_id": owner.engine_user_id}])


@dataclass(frozen=True)
class Existing:
    row: dict
    status: str
    stuck: bool


def own_existing(engine, platform: str, native_id: str, now: datetime | None = None) -> Existing | None:
    """Your own unfinished notetaker run for that meeting (the newest one), and whether it is stuck."""
    now = now or datetime.now(timezone.utc)
    runs = [row for row in engine.meetings(limit=100)
            if row.get("platform") == platform and str(row.get("native_meeting_id") or "") == native_id
            and (row.get("status") or "").lower() in UNFINISHED]
    if not runs:
        return None
    row = max(runs, key=lambda r: int(r.get("id") or 0))
    status = (row.get("status") or "").lower()
    changed = parse_time(row.get("updated_at")) or parse_time(row.get("created_at"))
    stuck = status == "requested" and changed is not None and (now - changed).total_seconds() > STUCK_AFTER_S
    return Existing(row, status, stuck)


ALREADY = {
    "requested": "{bot} is on its way to this meeting.",
    "joining": "{bot} is on its way to this meeting.",
    "awaiting_admission": "{bot} is waiting in this meeting's lobby: admit it there.",
    "needs_help": "{bot} needs help to get into this meeting.",
    "active": "{bot} is already recording this meeting.",
    "stopping": "{bot} is leaving this meeting. Send it again in a minute.",
}


@dataclass(frozen=True)
class Outcome:
    """Where to take the person after a refused send, and what to tell them."""
    path: str
    message: str = ""
    error: str = ""


def after_conflict(engine, url: str, bot_name: str, user_id: int, resender: "Resender", *, back: str = "/",
                   language: str | None = None, passcode: str | None = None) -> Outcome | None:
    """The engine refused a send because this account already has a notetaker run for that meeting. Take the person
    to it, or clear it when it is stuck and send a new one; None when the link can't be matched to a run."""
    parsed = parse_meeting_url(url)
    if parsed is None:
        return None
    try:
        existing = own_existing(engine, *parsed)
    except EngineError as error:
        return Outcome(back, error=str(error))
    if existing is None:
        return None
    meeting_id = int(existing.row["id"])
    if not existing.stuck:
        text = ALREADY.get(existing.status, "{bot} is already in this meeting.").format(bot=bot_name)
        return Outcome(f"/meetings/{meeting_id}", message=text)
    try:
        engine.stop_bot(*parsed)
    except EngineError as error:
        return Outcome(back, error=f"A {bot_name} for this meeting got stuck and Dialo couldn't clear it: {error}")
    resender.start(user_id, engine, meeting_id, url, bot_name, language, passcode)
    log.info("cleared stuck notetaker run %s", meeting_id)
    return Outcome(back, message=f"A {bot_name} for this meeting got stuck starting. Dialo cleared it and is sending "
                                 "a new one: it joins in about a minute.")


def _in_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="dialo-resend", daemon=True).start()


class Resender:
    """Sends a fresh notetaker once the engine has let go of a stuck one, in the background (one per meeting)."""

    def __init__(self, notify: Callable[[int, str, int | None], None], *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, run: Callable[[Callable[[], None]], None] = _in_thread):
        self.notify, self.sleep, self.clock, self.run = notify, sleep, clock, run
        self._busy: set[tuple[int, int]] = set()
        self._lock = threading.Lock()

    def start(self, user_id: int, engine, old_meeting_id: int, url: str, bot_name: str, language: str | None,
              passcode: str | None) -> bool:
        key = (int(user_id), int(old_meeting_id))
        with self._lock:
            if key in self._busy:
                return False
            self._busy.add(key)

        def work() -> None:
            try:
                self._resend(user_id, engine, old_meeting_id, url, bot_name, language, passcode)
            except Exception:                               # a background thread must never die silently
                log.exception("resend for meeting %s failed", old_meeting_id)
                self.notify(user_id, "Dialo couldn't send the notetaker again. Send it from Meetings.", old_meeting_id)
            finally:
                with self._lock:
                    self._busy.discard(key)

        self.run(work)
        return True

    def _resend(self, user_id, engine, old_meeting_id, url, bot_name, language, passcode) -> None:
        deadline = self.clock() + RESEND_WAIT_S
        while not _let_go(engine, old_meeting_id):
            if self.clock() >= deadline:
                self.notify(user_id, "The stuck notetaker for this meeting didn't clear in time, so Dialo couldn't "
                                     "send a new one. Send it again in a few minutes.", old_meeting_id)
                return
            self.sleep(RESEND_POLL_S)
        try:
            engine.send_bot(url, bot_name, language=language, passcode=passcode)
        except EngineError as error:
            if error.status == 409 and _already_going(engine, url, old_meeting_id):
                return
            self.notify(user_id, f"Dialo cleared a stuck notetaker but couldn't send a new one: {error}", old_meeting_id)
            return
        log.info("resent the notetaker after clearing meeting %s", old_meeting_id)


def _let_go(engine, meeting_id: int) -> bool:
    """The engine has finished with the old run, or no longer has it for this key at all."""
    try:
        return (engine.meeting(meeting_id).get("status") or "").lower() in TERMINAL
    except EngineError as error:
        return error.refused                                # gone: nothing holds the meeting any more


def _already_going(engine, url: str, old_meeting_id: int) -> bool:
    """A send was refused because another notetaker of this account is already on its way to (or in) the meeting,
    sent by hand or by the calendar in the meantime: that is what the resend was for."""
    parsed = parse_meeting_url(url)
    try:
        existing = own_existing(engine, *parsed) if parsed else None
    except EngineError:
        return False
    if existing is None or existing.stuck or int(existing.row.get("id") or 0) == int(old_meeting_id):
        return False
    log.info("no resend needed for meeting %s: run %s is already %s", old_meeting_id, existing.row.get("id"),
             existing.status)
    return True


def bell_resender(data_dir: Path) -> Resender:
    """The app's Resender: what it can't do reaches the person as a notification."""
    alerts = NotificationStore(data_dir / "dialo.db")
    return Resender(lambda user_id, text, meeting_id: alerts.add(user_id, "notetaker", text, meeting_id=meeting_id))
