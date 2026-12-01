"""MongoDB user activity tracking (audit / usage log).

Records who did what (signup, login, login_failed, chat queries) with
privacy-preserving IP hashes and secret redaction so raw IPs and API keys
are never persisted.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from mongo import ACTIVITY_COLLECTION
from security import redact_secrets

logger = logging.getLogger(__name__)


def hash_client_ip(client_ip: str, secret: str) -> str:
    """Return a short keyed HMAC of the client IP (never stores the raw IP)."""
    return hmac.new(
        secret.encode("utf-8"),
        (client_ip or "unknown").encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]


def _sanitize_details(details: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not details:
        return {}
    sanitized: dict[str, Any] = {}
    for key, value in details.items():
        if isinstance(value, str):
            sanitized[key] = redact_secrets(value, limit=2000)
        else:
            sanitized[key] = value
    return sanitized


async def log_activity(
    db_getter: Callable[[], Awaitable[Any]],
    *,
    action: str,
    user_id: Optional[str] = None,
    email: Optional[str] = None,
    ip_hash: Optional[str] = None,
    user_agent: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Insert an activity event into MongoDB ``activity_logs``.

    Failures are logged and swallowed so tracking never breaks a user request.
    """
    try:
        db = await db_getter()
        if db is None:
            return
        doc = {
            "action": action,
            "user_id": user_id,
            "email": email,
            "ip_hash": ip_hash,
            "user_agent": (user_agent or "")[:256] or None,
            "details": _sanitize_details(details),
            "created_at": datetime.now(timezone.utc),
        }
        await db[ACTIVITY_COLLECTION].insert_one(doc)
    except Exception as error:  # noqa: BLE001 - tracking must never fail the request
        logger.warning("Failed to write activity log (%s): %s", action, redact_secrets(str(error)))


async def get_user_activity(
    db_getter: Callable[[], Awaitable[Any]],
    *,
    user_id: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return the most recent activity events for ``user_id``."""
    db = await db_getter()
    if db is None:
        return []
    safe_limit = max(1, min(limit, 100))
    cursor = (
        db[ACTIVITY_COLLECTION]
        .find(
            {"user_id": user_id},
            {"_id": 0, "action": 1, "email": 1, "details": 1, "created_at": 1},
        )
        .sort("created_at", -1)
        .limit(safe_limit)
    )
    items: list[dict[str, Any]] = []
    async for doc in cursor:
        created_at = doc.get("created_at")
        if isinstance(created_at, datetime):
            doc["created_at"] = created_at.isoformat()
        items.append(doc)
    return items
