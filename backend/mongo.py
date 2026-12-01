"""MongoDB connection management and collection indexes.

The project uses MongoDB for two security-sensitive concerns:

* ``quota_usage``  - atomic daily free-tier counters (per user, per IP, global)
* ``byok_keys``    - AES-256-GCM encrypted bring-your-own-key envelopes
* ``security_settings`` - the persisted quota-hash pepper (if not provided env)

Firestore remains the vector store for the documentation corpus. MongoDB is
never used to store plaintext API keys or raw client IP addresses.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from config import redact_mongo_uri, settings
from security import redact_secrets

logger = logging.getLogger(__name__)

QUOTA_COLLECTION = "quota_usage"
BYOK_COLLECTION = "byok_keys"
ACTIVITY_COLLECTION = "activity_logs"


class MongoState:
    """Lazy, resilient Mongo connection shared by the whole application.

    Startup does not fail when Mongo is unreachable: ``/health`` and BYOK
    header mode keep working, while free-tier requests fail closed (503) until
    the database is reachable again. Reconnection attempts are rate limited so
    an outage does not add a multi-second delay to every request.
    """

    def __init__(self, uri: str, db_name: str, timeout_ms: int = 3000) -> None:
        self._uri = uri
        self._db_name = db_name
        self._timeout_ms = timeout_ms
        self._client: Optional[AsyncMongoClient] = None
        self._db: Any = None
        self._available = False
        self._last_error: Optional[str] = None
        self._last_attempt = 0.0
        self._retry_cooldown_seconds = 10.0
        self._indexes_ready = False

    @property
    def available(self) -> bool:
        return self._available

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    def _new_client(self) -> AsyncMongoClient:
        return AsyncMongoClient(
            self._uri,
            serverSelectionTimeoutMS=self._timeout_ms,
            connectTimeoutMS=self._timeout_ms,
            socketTimeoutMS=max(self._timeout_ms * 2, 5000),
            waitQueueTimeoutMS=max(self._timeout_ms * 2, 5000),
            retryWrites=True,
            maxPoolSize=20,
            tz_aware=True,
            appname="gcp-live-rag-agent",
        )

    async def connect(self) -> bool:
        """Open the connection (idempotent) and verify it with a ping."""
        if self._db is not None:
            return True

        self._last_attempt = time.monotonic()
        client: Optional[AsyncMongoClient] = None
        try:
            client = self._new_client()
            await client.admin.command("ping")
        except Exception as error:  # noqa: BLE001 - any driver error means offline
            self._last_error = redact_secrets(str(error))
            self._available = False
            logger.warning(
                "MongoDB unavailable at %s: %s",
                redact_mongo_uri(self._uri),
                self._last_error,
            )
            if client is not None:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001
                    pass
            return False

        self._client = client
        self._db = client[self._db_name]
        self._available = True
        self._last_error = None
        logger.info("Connected to MongoDB database %s", self._db_name)
        # Create TTL indexes on every (re)connect so a database that came back
        # after a startup outage still gets expiry cleanup.
        await self._create_indexes(self._db)
        return True

    async def get_db(self) -> Any:
        """Return the database handle, or ``None`` while Mongo is down.

        Reconnection attempts are throttled to avoid a 3 s stall on every
        request during an outage.
        """
        if self._db is not None:
            return self._db

        if time.monotonic() - self._last_attempt < self._retry_cooldown_seconds:
            return None

        await self.connect()
        return self._db

    async def ping(self) -> bool:
        """Lightweight health probe used by ``GET /health``."""
        if self._client is None:
            return await self.connect()
        try:
            await self._client.admin.command("ping")
            self._available = True
            self._last_error = None
            return True
        except Exception as error:  # noqa: BLE001
            self._available = False
            self._last_error = redact_secrets(str(error))
            logger.warning("MongoDB ping failed: %s", self._last_error)
            return False

    async def _create_indexes(self, db: Any) -> None:
        if self._indexes_ready:
            return
        try:
            await db[QUOTA_COLLECTION].create_index(
                "expires_at",
                expireAfterSeconds=0,
                name="quota_ttl",
            )
            await db[QUOTA_COLLECTION].create_index(
                [("scope", 1), ("day", 1)],
                name="quota_scope_day",
            )
            await db[BYOK_COLLECTION].create_index(
                "expires_at",
                expireAfterSeconds=0,
                name="byok_ttl",
            )
            await db[ACTIVITY_COLLECTION].create_index(
                [("created_at", -1)],
                name="activity_created_at",
            )
            await db[ACTIVITY_COLLECTION].create_index(
                [("user_id", 1), ("created_at", -1)],
                name="activity_user_time",
            )
            await db[ACTIVITY_COLLECTION].create_index(
                [("action", 1), ("created_at", -1)],
                name="activity_action_time",
            )
            self._indexes_ready = True
        except PyMongoError as error:
            # Index creation is an optimization, not a reason to refuse traffic.
            logger.warning("Could not create MongoDB indexes: %s", redact_secrets(str(error)))

    async def ensure_indexes(self) -> None:
        """Create TTL and lookup indexes (safe to call repeatedly)."""
        db = await self.get_db()
        if db is None:
            return
        await self._create_indexes(db)

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._db = None
        self._available = False
        self._indexes_ready = False
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001 - shutdown must be quiet
                pass


mongo_state = MongoState(
    uri=settings.mongo_uri,
    db_name=settings.mongo_db_name,
    timeout_ms=settings.mongo_timeout_ms,
)


async def ensure_indexes() -> None:
    await mongo_state.ensure_indexes()
