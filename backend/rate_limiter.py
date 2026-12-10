"""Persistent daily quota system for the free tier, backed by Firestore.

Counters live in the ``rate_limits`` collection of the Firestore database
(europe-west1), so the quota survives restarts and is shared across replicas:

    user_{utc_date}_{ip_hash}   per-client daily counter (DAILY_USER_LIMIT)
    global_{utc_date}           whole-platform daily counter (DAILY_GLOBAL_LIMIT)

Client IPs are SHA-256 hashed (first 16 hex chars) before storage: the document
key stays deterministic for atomic transactions while the raw IP is never
written to the database (GDPR data-minimization).

Both counters are checked and incremented inside a single Firestore
transaction, so concurrent requests can never exceed the limits. User-supplied
Groq API keys bypass this module.

If Firestore is temporarily unavailable the limiter fails open (the request is
allowed and a warning is logged): quota protection is best-effort for a demo
pool, and the RAG search itself would fail without Firestore anyway.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from firebase_admin import firestore as fs
from google.cloud.firestore_v1.transaction import Transaction

logger = logging.getLogger(__name__)

DAILY_USER_LIMIT = 3
DAILY_GLOBAL_LIMIT = 150
RATE_LIMITS_COLLECTION = "rate_limits"

USER_QUOTA_EXCEEDED = (
    "USER_QUOTA_EXCEEDED: Daily free limit (3 queries) reached. "
    "Please enter your own Groq API key to continue without limits."
)
GLOBAL_QUOTA_EXCEEDED = (
    "GLOBAL_QUOTA_EXCEEDED: Daily community free quota reached. "
    "Please enter your own Groq API key to continue."
)


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def hash_ip(client_ip: str) -> str:
    """Deterministic, non-reversible document key component for a client IP."""
    return hashlib.sha256((client_ip or "unknown").encode("utf-8")).hexdigest()[:16]


class RateLimiter:
    """Firestore-backed daily quota tracker (per-IP + global shield)."""

    def __init__(
        self,
        daily_user_limit: int = DAILY_USER_LIMIT,
        daily_global_limit: int = DAILY_GLOBAL_LIMIT,
    ) -> None:
        self.daily_user_limit = daily_user_limit
        self.daily_global_limit = daily_global_limit
        self._client = None

    def _firestore(self):
        if self._client is None:
            from agent.rag_tool import get_firestore_client

            self._client = get_firestore_client()
        return self._client

    def _user_ref(self, client_ip: str, day: str):
        key = f"user_{day}_{hash_ip(client_ip)}"
        return self._firestore().collection(RATE_LIMITS_COLLECTION).document(key)

    def _global_ref(self, day: str):
        key = f"global_{day}"
        return self._firestore().collection(RATE_LIMITS_COLLECTION).document(key)

    def _reserve(self, client_ip: str) -> tuple[bool, str | None, int]:
        """Atomically check and reserve one free query. Returns (allowed, error, remaining)."""
        db = self._firestore()
        day = _today_utc()
        user_ref = self._user_ref(client_ip, day)
        global_ref = self._global_ref(day)
        transaction: Transaction = db.transaction()

        @fs.transactional
        def reserve_in_transaction(tx: Transaction) -> tuple[bool, str | None, int]:
            now = datetime.now(timezone.utc).isoformat()
            user_snap = user_ref.get(transaction=tx)
            global_snap = global_ref.get(transaction=tx)
            user_count = int(user_snap.get("count")) if user_snap.exists else 0
            global_count = int(global_snap.get("count")) if global_snap.exists else 0

            if global_count >= self.daily_global_limit:
                return False, GLOBAL_QUOTA_EXCEEDED, 0
            if user_count >= self.daily_user_limit:
                return False, USER_QUOTA_EXCEEDED, 0

            new_user_count = user_count + 1
            tx.set(
                user_ref,
                {"count": new_user_count, "updated_at": now},
                merge=True,
            )
            tx.set(
                global_ref,
                {"count": global_count + 1, "updated_at": now},
                merge=True,
            )
            return True, None, max(0, self.daily_user_limit - new_user_count)

        return reserve_in_transaction(transaction)

    def check(self, client_ip: str) -> tuple[bool, str | None, int]:
        """Reserve one free query for ``client_ip``.

        Returns ``(allowed, error_message, remaining_free_queries)``. When
        allowed, both counters have already been incremented atomically.
        """
        try:
            return self._reserve(client_ip)
        except Exception as error:  # noqa: BLE001 - quota must not hard-break chat
            logger.warning(
                "Rate limiter unavailable, failing open for this request: %s", error
            )
            return True, None, self.daily_user_limit - 1

    def remaining_for(self, client_ip: str) -> int:
        """Remaining free queries for this IP within the current UTC day."""
        try:
            snap = self._user_ref(client_ip, _today_utc()).get()
            used = int(snap.get("count")) if snap.exists else 0
            return max(0, self.daily_user_limit - used)
        except Exception:  # noqa: BLE001
            return self.daily_user_limit


# Shared limiter instance used by the FastAPI app.
limiter = RateLimiter()
