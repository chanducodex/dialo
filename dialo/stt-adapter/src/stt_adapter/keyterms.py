"""Key terms: product, company and customer names the speech model should listen for.

They come from STT_KEYTERMS (comma or line separated) and from STT_KEYTERMS_FILE, one term per line, which an admin
edits while the adapter runs: the file is read again whenever it changes. Deepgram takes them as repeated `keyterm`
parameters on Nova-3 and Flux, at most 500 tokens per request, so the list is trimmed to a safe budget. The terms are
never logged.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from collections.abc import Iterable

from .logsafe import log_event

log = logging.getLogger("stt_adapter.keyterms")
MAX_TERMS = 100
MAX_TERM_CHARS = 100
TOKEN_BUDGET = 450                 # Deepgram refuses more than 500 tokens of key terms; the estimate is rough
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
KEYTERM_MODELS = ("nova-3", "flux")


def estimate_tokens(term: str) -> int:
    """A deliberately high guess at a term's tokens: about one per three characters."""
    return max(1, math.ceil(len(term) / 3))


def clean_terms(raw: Iterable[str]) -> tuple[str, ...]:
    """Trimmed, single-spaced, unique (ignoring case) terms, in order, inside the count and token budget."""
    kept: list[str] = []
    seen: set[str] = set()
    tokens = 0
    for item in raw:
        term = " ".join(str(item).split())
        if not term or len(term) > MAX_TERM_CHARS or CONTROL.search(str(item).strip(" \t\r\n")):
            continue
        if term.casefold() in seen:
            continue
        cost = estimate_tokens(term)
        if len(kept) >= MAX_TERMS or tokens + cost > TOKEN_BUDGET:
            break
        kept.append(term)
        seen.add(term.casefold())
        tokens += cost
    return tuple(kept)


def split_setting(raw: str) -> tuple[str, ...]:
    """STT_KEYTERMS: terms separated by commas or new lines."""
    return clean_terms(re.split(r"[,\n]", raw or ""))


def parse_file_text(text: str) -> tuple[str, ...]:
    """A key-terms file: one term per line; blank lines and lines starting with # are skipped."""
    return clean_terms(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def supports_keyterms(model: str) -> bool:
    return (model or "").strip().lower().startswith(KEYTERM_MODELS)


class KeytermSource:
    """The terms for each request: the fixed ones, then the file's (re-read when its size or time changes)."""

    def __init__(self, fixed: tuple[str, ...], path: str = "") -> None:
        self._fixed, self._path = tuple(fixed), path
        self._stamp: tuple[float, int] | None = None
        self._from_file: tuple[str, ...] = ()
        self._lock = threading.Lock()

    def _file_terms(self) -> tuple[str, ...]:
        try:
            stat = os.stat(self._path)
        except OSError:
            return ()
        stamp = (stat.st_mtime, stat.st_size)
        with self._lock:
            if stamp != self._stamp:
                try:
                    with open(self._path, encoding="utf-8") as handle:
                        self._from_file = parse_file_text(handle.read(64 * 1024))
                    self._stamp = stamp
                except (OSError, UnicodeDecodeError):
                    log_event(log, logging.WARNING, "keyterms_file_unreadable", ok=False)
            return self._from_file

    def terms(self) -> tuple[str, ...]:
        extra = self._file_terms() if self._path else ()
        return clean_terms((*self._fixed, *extra))
