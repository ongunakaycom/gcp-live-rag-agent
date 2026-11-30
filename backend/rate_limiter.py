"""Hybrid daily quota system for the free tier (OpenCode-style).

Two independent counters, both reset at midnight UTC:

    - Per-IP daily limit for guest users  (DAILY_USER_LIMIT)
    - Global daily limit for the community (DAILY_GLOBAL_LIMIT)

Counters live in memory: on serverless/free-tier hosts a restart simply resets
the counters, which is acceptable for a demo quota pool. BYOK users never hit
this limiter at all.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from datetime import datetime, timezone

DAILY_USER_LIMIT = 3
DAILY_GLOBAL_LIMIT = 150

USER_QUOTA_EXCEEDED = (
    "USER_QUOTA_EXCEEDED: Daily free limit (3 queries) reached. "
    "Please enter your own Gemini API key to continue without limits."
)
GLOBAL_QUOTA_EXCEEDED = (
    "GLOBAL_QUOTA_EXCEEDED: Daily community free quota reached. "
    "Please enter your own Gemini API key to continue."
)


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class RateLimiter:
    """In-memory daily quota tracker with per-IP and global counters."""

    def __init__(
        self,
        daily_user_limit: int = DAILY_USER_LIMIT,
        daily_global_limit: int = DAILY_GLOBAL_LIMIT,
    ) -> None:
        self.daily_user_limit = daily_user_limit
        self.daily_global_limit = daily_global_limit
        self._lock = threading.Lock()
        self._day = _today_utc()
        self._per_ip: dict[str, int] = defaultdict(int)
        self._global_count = 0

    def _rollover_if_needed(self) -> None:
        today = _today_utc()
        if today != self._day:
            self._day = today
            self._per_ip = defaultdict(int)
            self._global_count = 0

    def check(self, client_ip: str) -> tuple[bool, str | None]:
        """Reserve one free query for ``client_ip``.

        Returns ``(allowed, error_message)``. When allowed, the counter has
        already been incremented, so callers must only call this once per
        accepted request and treat a rejection as final.
        """
        with self._lock:
            self._rollover_if_needed()

            if self._global_count >= self.daily_global_limit:
                return False, GLOBAL_QUOTA_EXCEEDED
            if self._per_ip[client_ip] >= self.daily_user_limit:
                return False, USER_QUOTA_EXCEEDED

            self._per_ip[client_ip] += 1
            self._global_count += 1
            return True, None

    def remaining_for(self, client_ip: str) -> int:
        """Remaining free queries for this IP within the current UTC day."""
        with self._lock:
            self._rollover_if_needed()
            used = self._per_ip.get(client_ip, 0)
            return max(0, self.daily_user_limit - used)

    def global_remaining(self) -> int:
        with self._lock:
            self._rollover_if_needed()
            return max(0, self.daily_global_limit - self._global_count)


# Shared limiter instance used by the FastAPI app.
limiter = RateLimiter()
