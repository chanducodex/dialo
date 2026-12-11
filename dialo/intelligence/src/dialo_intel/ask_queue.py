"""The line for Dialo AI: questions wait their turn for Claude instead of being turned away.

A few questions are answered at once (each holds a Claude call: a CLI process, or an API request) and the rest wait
in the order they came. Each person has at most one question in the line, waiting or being answered, so nobody can
fill it alone. A page can ask where a person's question is (`place`): being answered, or how many are ahead of it.

Two ways in: `turn`, for a request that waits for its answer (the meeting, account, chat and search pages), and
`submit`, which answers on a thread of its own so the request can return at once and the page can show the
person's place (Quick ask). A question that waits longer than `max_wait_s`, or finds the line full, is refused with
ASK_BUSY. Work that has something to show without Claude (the week's story has its templated one) asks for a slot
with `wait_s=0` and never waits behind people's questions.
"""
from __future__ import annotations

import itertools
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, TypeVar

ASK_BUSY = "Dialo AI is answering other questions right now. Try again in a moment."
AT_ONCE_CLI = 2              # each answer is a Claude CLI process on this machine
AT_ONCE_API = 6              # each answer is an Anthropic API request: the machine does little of the work
MAX_WAITING = 12             # questions waiting at once, for everyone together
MAX_WAIT_S = 180.0           # the longest a question waits for a free slot before it gives up

T = TypeVar("T")


@dataclass(frozen=True)
class Ticket:
    id: int
    user_id: int
    kind: str = ""           # which page asked: "ask", "chat", ...
    label: str = ""          # the question, for the person's own page (never logged)


class AskBusy(RuntimeError):
    """The person already has a question in the line, the line is full, or the wait ran out."""


def capacity_for(service) -> int:
    """How many questions to answer at once with this service's back end."""
    return AT_ONCE_API if str(getattr(service, "model_name", "")).startswith("claude-api") else AT_ONCE_CLI


class AskQueue:
    def __init__(self, at_once: int = AT_ONCE_CLI, max_waiting: int = MAX_WAITING,
                 max_wait_s: float = MAX_WAIT_S) -> None:
        self._at_once, self._max_waiting, self._max_wait_s = max(1, int(at_once)), max_waiting, max_wait_s
        self._waiting: tuple[Ticket, ...] = ()
        self._running: tuple[Ticket, ...] = ()
        self._ids = itertools.count(1)
        self._changed = threading.Condition()

    @property
    def at_once(self) -> int:
        return self._at_once

    def set_at_once(self, at_once: int) -> None:
        with self._changed:
            self._at_once = max(1, int(at_once))
            self._promote()

    # ---- the line -------------------------------------------------------------------------------------------
    def _promote(self) -> None:
        """Move the first in line into free slots (the caller holds the lock)."""
        while self._waiting and len(self._running) < self._at_once:
            self._running, self._waiting = (*self._running, self._waiting[0]), self._waiting[1:]
        self._changed.notify_all()

    def join(self, user_id: int, kind: str = "", label: str = "") -> Ticket:
        """A place in the line, or AskBusy when this person already has one or the line is full."""
        with self._changed:
            if any(t.user_id == user_id for t in (*self._running, *self._waiting)):
                raise AskBusy(ASK_BUSY)
            if len(self._waiting) >= self._max_waiting and len(self._running) >= self._at_once:
                raise AskBusy(ASK_BUSY)
            ticket = Ticket(next(self._ids), int(user_id), kind, label)
            self._waiting = (*self._waiting, ticket)
            self._promote()
            return ticket

    def wait_turn(self, ticket: Ticket, timeout_s: float | None = None) -> bool:
        """Wait until the ticket is being answered; False when the wait ran out (it is then still in the line)."""
        with self._changed:
            return self._changed.wait_for(lambda: ticket in self._running,
                                          self._max_wait_s if timeout_s is None else timeout_s)

    def leave(self, ticket: Ticket) -> None:
        with self._changed:
            self._running = tuple(t for t in self._running if t != ticket)
            self._waiting = tuple(t for t in self._waiting if t != ticket)
            self._promote()

    def ticket_of(self, user_id: int) -> Ticket | None:
        with self._changed:
            return next((t for t in (*self._running, *self._waiting) if t.user_id == user_id), None)

    def place(self, user_id: int) -> tuple[bool, int] | None:
        """(being answered, how many are ahead of it in the line) for this person's question, or None."""
        with self._changed:
            if any(t.user_id == user_id for t in self._running):
                return True, 0
            ahead = next((i for i, t in enumerate(self._waiting) if t.user_id == user_id), None)
            return None if ahead is None else (False, ahead)

    # ---- the two ways in ------------------------------------------------------------------------------------
    @contextmanager
    def turn(self, user_id: int, kind: str = "", label: str = "", wait_s: float | None = None):
        """Wait for this person's turn, then hold a slot for the block. Raises AskBusy (ASK_BUSY) when refused.
        `wait_s` caps the wait (0: only a free slot now), for work that has something to show without Claude."""
        ticket = self.join(user_id, kind, label)
        try:
            if not self.wait_turn(ticket, wait_s):
                raise AskBusy(ASK_BUSY)
            yield ticket
        finally:
            self.leave(ticket)

    def submit(self, user_id: int, work: Callable[[], T], kind: str = "", label: str = "") -> tuple[Ticket, Future]:
        """Join the line now and answer on a thread of its own when the turn comes. The future holds the answer,
        or the error (AskBusy when the wait ran out). The slot is free again before the future is settled."""
        ticket, future = self.join(user_id, kind, label), Future()

        def run() -> None:
            result, failure = None, None
            try:
                future.set_running_or_notify_cancel()
                if not self.wait_turn(ticket):
                    raise AskBusy(ASK_BUSY)
                result = work()
            except BaseException as error:          # handed to whoever waits on the future, never lost
                failure = error
            finally:
                self.leave(ticket)
            if failure is not None:
                future.set_exception(failure)
            else:
                future.set_result(result)

        threading.Thread(target=run, daemon=True, name=f"dialo-ask-{ticket.id}").start()
        return ticket, future
