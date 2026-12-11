"""A sliding-window counter per key, for sign-in failures and sign-in requests (in memory, per process)."""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class LoginLimiter:
    """A sliding window per key: `failed` counts a failure, `blocked` reads, `allow` counts every request."""

    def __init__(self, attempts: int = 10, window_s: int = 300, max_keys: int = 5000) -> None:
        self.attempts, self.window_s, self.max_keys = attempts, window_s, max_keys
        self._seen: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, *keys: str, now: float | None = None) -> bool:
        """Count one attempt against every key; refuse (counting nothing) if any is spent."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._seen) > self.max_keys:
                self._prune(now)
            windows = [self._window(key, now) for key in keys]
            if any(len(w) >= self.attempts for w in windows):
                return False
            for window in windows:
                window.append(now)
            return True

    def blocked(self, *keys: str, now: float | None = None) -> bool:
        """Whether any key has spent its window (reading never adds a key)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            return any(len(self._window(key, now)) >= self.attempts for key in keys if key in self._seen)

    def failed(self, *keys: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._seen) > self.max_keys:
                self._prune(now)
            for key in keys:
                self._window(key, now).append(now)

    def _window(self, key: str, now: float) -> deque:
        seen = self._seen[key]
        while seen and now - seen[0] > self.window_s:
            seen.popleft()
        return seen

    def _prune(self, now: float) -> None:
        self._seen = defaultdict(deque, {k: v for k, v in self._seen.items() if v and now - v[-1] <= self.window_s})
