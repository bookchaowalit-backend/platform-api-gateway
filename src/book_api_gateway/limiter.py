"""Small fixed-window limiter used by the local gateway pilot."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class UpstreamCapacity:
    """Admit proxy requests without waiting and reserve capacity for other systems."""

    def __init__(self, limit: int, per_system: int) -> None:
        self.limit = limit
        self.per_system = per_system
        self._active = 0
        self._by_system: dict[str | None, int] = {}
        self._lock = threading.Lock()

    @contextmanager
    def slot(self, system: str | None) -> Iterator[str | None]:
        """Yield the scope of an overload, or None while holding a slot."""
        rejection = None
        with self._lock:
            active_for_system = self._by_system.get(system, 0)
            if self._active >= self.limit:
                rejection = "global"
            elif active_for_system >= self.per_system:
                rejection = "system"
            else:
                self._active += 1
                self._by_system[system] = active_for_system + 1
        try:
            yield rejection
        finally:
            if rejection is None:
                with self._lock:
                    self._active -= 1
                    remaining = self._by_system[system] - 1
                    if remaining:
                        self._by_system[system] = remaining
                    else:
                        del self._by_system[system]


class FixedWindowRateLimiter:
    """Limit each key to ``limit`` requests in a monotonic time window.

    Memory is bounded: when more than ``max_keys`` windows are tracked, expired
    windows are dropped first and, if that is not enough, the oldest windows
    are evicted. Evicting an active window only resets that key's count, so
    the bound can never block a request that would otherwise be allowed.
    """

    def __init__(
        self,
        limit: int,
        *,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ):
        if limit <= 0 or window_seconds <= 0 or max_keys <= 0:
            raise ValueError("limit, window_seconds and max_keys must be greater than zero")
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self.max_keys = max_keys
        self._windows: dict[str, tuple[float, int]] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._windows)

    def _prune(self, now: float) -> None:
        """Drop expired windows, then the oldest ones, down to ``max_keys``."""

        self._windows = {
            key: value for key, value in self._windows.items() if now - value[0] < self.window_seconds
        }
        overflow = len(self._windows) - self.max_keys
        if overflow > 0:
            oldest = sorted(self._windows, key=lambda key: self._windows[key][0])[:overflow]
            for key in oldest:
                del self._windows[key]

    def allow(self, key: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)`` for one request."""

        now = self.clock()
        with self._lock:
            window_start, count = self._windows.get(key, (now, 0))
            if now - window_start >= self.window_seconds:
                window_start, count = now, 0
            if count >= self.limit:
                retry_after = max(1, math.ceil(self.window_seconds - (now - window_start)))
                self._windows[key] = (window_start, count)
                return False, retry_after
            self._windows[key] = (window_start, count + 1)
            if len(self._windows) > self.max_keys:
                self._prune(now)
            return True, 0

    def is_blocked(self, key: str) -> int:
        """Return seconds until ``key`` may try again, or 0; never counts a request."""

        now = self.clock()
        with self._lock:
            window_start, count = self._windows.get(key, (now, 0))
            if now - window_start >= self.window_seconds or count < self.limit:
                return 0
            return max(1, math.ceil(self.window_seconds - (now - window_start)))
