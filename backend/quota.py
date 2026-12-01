"""MongoDB-backed daily free-tier quotas.

Design goals:

* **Atomic** - a single ``find_one_and_update`` per counter guarantees that
  concurrent requests can never exceed the limit, without requiring a replica
  set / multi-document transaction.
* **Privacy-first** - only HMAC identifiers are stored; raw IP addresses and
  browser ids never reach the database.
* **Self-cleaning** - every document carries ``expires_at`` and a MongoDB TTL
  index removes it one day after the quota window closes.
* **Fail closed by default** - if MongoDB is unavailable the free tier returns
  503 instead of silently becoming unlimited. Set ``QUOTA_FAIL_MODE=open`` to
  prefer availability for a demo.

Document shape (collection ``quota_usage``)::

    {
      "_id": "u:2026-12-01:<hmac>",
      "scope": "user" | "ip" | "global",
      "day": "2026-12-01",
      "subject_hash": "<hmac>",          # omitted for global
      "count": 1,
      "created_at": ISODate,
      "updated_at": ISODate,
      "expires_at": ISODate              # TTL index
    }
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Callable, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from config import Settings
from security import (
    ResolvedIdentity,
    redact_secrets,
    seconds_until_utc_midnight,
    utc_day,
    utcnow,
)

logger = logging.getLogger(__name__)

QUOTA_COLLECTION = "quota_usage"

USER_QUOTA_EXCEEDED_TEMPLATE = (
    "USER_QUOTA_EXCEEDED: Daily free limit ({limit} queries) reached. "
    "Please enter your own Gemini API key to continue without limits."
)
IP_QUOTA_EXCEEDED = (
    "IP_QUOTA_EXCEEDED: Too many free queries from this network today. "
    "Please enter your own Gemini API key to continue."
)
GLOBAL_QUOTA_EXCEEDED = (
    "GLOBAL_QUOTA_EXCEEDED: Daily community free quota reached. "
    "Please enter your own Gemini API key to continue."
)
QUOTA_UNAVAILABLE = (
    "QUOTA_UNAVAILABLE: The quota service is temporarily unavailable. "
    "Please try again shortly, or use your own Gemini API key."
)


def user_quota_message(limit: int) -> str:
    return USER_QUOTA_EXCEEDED_TEMPLATE.format(limit=limit)

_COLLECTION_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


@dataclass(frozen=True, slots=True)
class QuotaDecision:
    allowed: bool
    limit: int
    remaining: int
    reason: str  # ok | user_limit | ip_limit | global_limit | unavailable
    retry_after: Optional[int]
    reserved_keys: tuple[str, ...] = ()
    detail: Optional[str] = None


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    available: bool
    limit: int
    remaining: Optional[int]
    resets_at: datetime


class QuotaService:
    """Atomic per-user, per-IP and global daily counters in MongoDB."""

    def __init__(
        self,
        mongo_state: Any,
        settings: Settings,
        *,
        collection_name: str = QUOTA_COLLECTION,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        if not _COLLECTION_RE.fullmatch(collection_name):
            raise ValueError("Invalid quota collection name.")
        self._mongo = mongo_state
        self._settings = settings
        self._collection_name = collection_name
        self._clock = clock

    # -- public API -------------------------------------------------------

    async def reserve(self, identity: ResolvedIdentity) -> QuotaDecision:
        """Reserve one free query, or explain why it is not allowed."""
        now = self._now()
        day = utc_day(now)
        reset_at = self._reset_at(now)
        expires_at = reset_at + timedelta(days=1)
        retry_after = seconds_until_utc_midnight(now)

        db = await self._get_db()
        if db is None:
            return self._unavailable(retry_after)

        reserved: list[str] = []
        try:
            user_key = f"u:{day}:{identity.subject_hash}"
            allowed, limit, remaining = await self._try_increment(
                db,
                key=user_key,
                limit=self._settings.quota_user_daily_limit,
                scope="user",
                day=day,
                subject_hash=identity.subject_hash,
                now=now,
                expires_at=expires_at,
            )
            if not allowed:
                return QuotaDecision(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    reason="user_limit",
                    retry_after=retry_after,
                    detail=user_quota_message(self._settings.quota_user_daily_limit),
                )
            reserved.append(user_key)

            if self._settings.quota_ip_daily_limit > 0:
                ip_key = f"ip:{day}:{identity.ip_hash}"
                allowed, limit, _ = await self._try_increment(
                    db,
                    key=ip_key,
                    limit=self._settings.quota_ip_daily_limit,
                    scope="ip",
                    day=day,
                    subject_hash=identity.ip_hash,
                    now=now,
                    expires_at=expires_at,
                )
                if not allowed:
                    await self._refund_many(db, reserved)
                    return QuotaDecision(
                        allowed=False,
                        limit=limit,
                        remaining=0,
                        reason="ip_limit",
                        retry_after=retry_after,
                        detail=IP_QUOTA_EXCEEDED,
                    )
                reserved.append(ip_key)

            global_key = f"g:{day}"
            allowed, limit, _ = await self._try_increment(
                db,
                key=global_key,
                limit=self._settings.quota_global_daily_limit,
                scope="global",
                day=day,
                subject_hash=None,
                now=now,
                expires_at=expires_at,
            )
            if not allowed:
                await self._refund_many(db, reserved)
                return QuotaDecision(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    reason="global_limit",
                    retry_after=retry_after,
                    detail=GLOBAL_QUOTA_EXCEEDED,
                )
            reserved.append(global_key)

            return QuotaDecision(
                allowed=True,
                limit=self._settings.quota_user_daily_limit,
                remaining=remaining,
                reason="ok",
                retry_after=None,
                reserved_keys=tuple(reserved),
            )
        except Exception as error:  # noqa: BLE001 - normalize driver/network errors
            logger.warning(
                "MongoDB quota reservation failed: %s", redact_secrets(str(error))
            )
            await self._refund_many(db, reserved)
            return self._unavailable(retry_after)

    async def refund(self, decision: QuotaDecision) -> None:
        """Give reserved slots back when the agent request ultimately fails."""
        if not decision.reserved_keys:
            return
        db = await self._get_db()
        if db is None:
            return
        await self._refund_many(db, list(decision.reserved_keys))

    async def remaining(self, identity: ResolvedIdentity) -> QuotaSnapshot:
        """Read-only remaining count for the UI (never creates a document)."""
        now = self._now()
        reset_at = self._reset_at(now)
        limit = self._settings.quota_user_daily_limit
        db = await self._get_db()
        if db is None:
            return QuotaSnapshot(available=False, limit=limit, remaining=None, resets_at=reset_at)

        try:
            doc = await db[self._collection_name].find_one(
                {"_id": f"u:{utc_day(now)}:{identity.subject_hash}"},
                {"count": 1},
            )
            used = int(doc.get("count", 0)) if doc else 0
            return QuotaSnapshot(
                available=True,
                limit=limit,
                remaining=max(0, limit - used),
                resets_at=reset_at,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("MongoDB quota read failed: %s", redact_secrets(str(error)))
            return QuotaSnapshot(available=False, limit=limit, remaining=None, resets_at=reset_at)

    # -- internals --------------------------------------------------------

    async def _get_db(self) -> Any:
        try:
            return await self._mongo.get_db()
        except Exception as error:  # noqa: BLE001
            logger.warning("MongoDB connection failed: %s", redact_secrets(str(error)))
            return None

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("Quota clock must return a timezone-aware datetime.")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _reset_at(now: datetime) -> datetime:
        return datetime.combine(
            now.date() + timedelta(days=1),
            time.min,
            tzinfo=timezone.utc,
        )

    async def _try_increment(
        self,
        db: Any,
        *,
        key: str,
        limit: int,
        scope: str,
        day: str,
        subject_hash: Optional[str],
        now: datetime,
        expires_at: datetime,
    ) -> tuple[bool, int, int]:
        """Atomically increment a counter if it is below ``limit``.

        Returns ``(allowed, limit, remaining)``. The first attempt uses
        ``upsert`` so a missing daily document is created atomically. A
        duplicate-key race is retried without upsert, which is what happens
        both when the counter is already at the limit and when two first-ever
        requests race to create the same document.
        """
        if limit <= 0:
            return False, 0, 0

        set_on_insert: dict[str, Any] = {
            "scope": scope,
            "day": day,
            "created_at": now,
            "expires_at": expires_at,
        }
        if subject_hash:
            set_on_insert["subject_hash"] = subject_hash

        query = {"_id": key, "count": {"$lt": limit}}
        update = {
            "$inc": {"count": 1},
            "$set": {"updated_at": now},
            "$setOnInsert": set_on_insert,
        }
        collection = db[self._collection_name]

        for attempt in range(2):
            try:
                doc = await collection.find_one_and_update(
                    query,
                    update,
                    upsert=(attempt == 0),
                    return_document=ReturnDocument.AFTER,
                )
            except DuplicateKeyError:
                # Existing document is at the limit, or another request won the
                # insert race. Retrying without upsert distinguishes the two.
                if attempt == 0:
                    continue
                return False, limit, 0

            if doc is None:
                return False, limit, 0
            count = int(doc.get("count", 0))
            return True, limit, max(0, limit - count)

        return False, limit, 0

    async def _refund_many(self, db: Any, keys: list[str]) -> None:
        for key in keys:
            try:
                await db[self._collection_name].update_one(
                    {"_id": key, "count": {"$gt": 0}},
                    {"$inc": {"count": -1}, "$set": {"updated_at": utcnow()}},
                )
            except Exception as error:  # noqa: BLE001 - compensation is best effort
                logger.warning(
                    "Could not refund quota key %s: %s",
                    key.rsplit(":", 1)[-1][:8],
                    redact_secrets(str(error)),
                )

    def _unavailable(self, retry_after: int) -> QuotaDecision:
        limit = self._settings.quota_user_daily_limit
        if self._settings.quota_fail_mode == "open":
            logger.warning(
                "Quota backend unavailable; failing open because QUOTA_FAIL_MODE=open."
            )
            return QuotaDecision(
                allowed=True,
                limit=limit,
                remaining=limit,
                reason="ok",
                retry_after=None,
                reserved_keys=(),
            )
        return QuotaDecision(
            allowed=False,
            limit=limit,
            remaining=0,
            reason="unavailable",
            retry_after=retry_after,
            detail=QUOTA_UNAVAILABLE,
        )
