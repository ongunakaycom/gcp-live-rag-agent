"""Integration tests for the MongoDB-backed free-tier quota.

These tests run against a real MongoDB (the docker-compose service or any
``MONGO_URI``). They verify the exact requirement: every anonymous user gets
three questions per UTC day, and the fourth is rejected.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest_asyncio

from config import Settings, settings
from quota import GLOBAL_QUOTA_EXCEEDED, IP_QUOTA_EXCEEDED, QuotaService
from security import IdentityService, ResolvedIdentity


def fixed_clock(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


@pytest_asyncio.fixture
async def quota_factory(mongo_state: Any):
    db = await mongo_state.get_db()
    collections: list[str] = []

    async def make(
        *,
        clock: Callable[[], datetime] | None = None,
        **overrides: Any,
    ) -> tuple[QuotaService, IdentityService, str]:
        effective: Settings = replace(settings, **overrides) if overrides else settings
        collection = f"quota_test_{uuid.uuid4().hex[:10]}"
        collections.append(collection)
        ids = IdentityService(mongo_state.get_db, effective)
        service = QuotaService(
            mongo_state,
            effective,
            collection_name=collection,
            clock=clock or fixed_clock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC)),
        )
        return service, ids, collection

    yield make

    for collection in collections:
        await db[collection].drop()


async def make_identity(
    ids: IdentityService,
    client_id: str,
    ip: str = "203.0.113.10",
) -> ResolvedIdentity:
    return ids.resolve(client_id, ip, await ids.pepper())


async def test_each_user_gets_exactly_twenty_questions_per_day(quota_factory):
    service, ids, _ = await quota_factory(quota_ip_daily_limit=0)
    identity = await make_identity(ids, "browser-user-one")

    decisions = [await service.reserve(identity) for _ in range(21)]

    assert [decision.allowed for decision in decisions] == [True] * 20 + [False]
    assert [decision.remaining for decision in decisions[:20]] == list(range(19, -1, -1))
    assert decisions[20].reason == "user_limit"
    assert decisions[20].detail and decisions[20].detail.startswith("USER_QUOTA_EXCEEDED")
    assert decisions[20].retry_after and decisions[20].retry_after > 0

    snapshot = await service.remaining(identity)
    assert snapshot.available is True
    assert snapshot.limit == 20
    assert snapshot.remaining == 0
    assert snapshot.resets_at > datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


async def test_users_have_independent_quotas(quota_factory):
    service, ids, _ = await quota_factory(quota_ip_daily_limit=0)
    first = await make_identity(ids, "browser-alpha")
    second = await make_identity(ids, "browser-beta")

    for _ in range(20):
        assert (await service.reserve(first)).allowed is True

    denied = await service.reserve(first)
    assert denied.allowed is False
    assert denied.reason == "user_limit"

    still_allowed = await service.reserve(second)
    assert still_allowed.allowed is True
    assert still_allowed.remaining == 19


async def test_quota_resets_at_utc_midnight(quota_factory):
    now = [datetime(2026, 12, 1, 23, 59, tzinfo=UTC)]
    service, ids, _ = await quota_factory(
        clock=lambda: now[0],
        quota_ip_daily_limit=0,
    )
    identity = await make_identity(ids, "browser-midnight")

    for _ in range(20):
        assert (await service.reserve(identity)).allowed is True
    assert (await service.reserve(identity)).allowed is False

    now[0] = datetime(2026, 12, 2, 0, 0, 1, tzinfo=UTC)
    fresh = await service.reserve(identity)
    assert fresh.allowed is True
    assert fresh.remaining == 19


async def test_per_ip_shield_limits_many_browser_ids(quota_factory):
    service, ids, _ = await quota_factory(
        quota_ip_daily_limit=2,
        quota_user_daily_limit=3,
        quota_global_daily_limit=100,
    )
    first = await make_identity(ids, "browser-ip-one", ip="198.51.100.7")
    second = await make_identity(ids, "browser-ip-two", ip="198.51.100.7")
    third = await make_identity(ids, "browser-ip-three", ip="198.51.100.7")

    assert (await service.reserve(first)).allowed is True
    assert (await service.reserve(second)).allowed is True

    denied = await service.reserve(third)
    assert denied.allowed is False
    assert denied.reason == "ip_limit"
    assert denied.detail == IP_QUOTA_EXCEEDED
    # The user slot reserved before the IP check must have been refunded.
    assert (await service.remaining(third)).remaining == 3


async def test_global_daily_cap(quota_factory):
    service, ids, _ = await quota_factory(
        quota_ip_daily_limit=0,
        quota_global_daily_limit=2,
    )
    identities = [
        await make_identity(ids, f"browser-global-{index}") for index in range(3)
    ]

    assert (await service.reserve(identities[0])).allowed is True
    assert (await service.reserve(identities[1])).allowed is True

    denied = await service.reserve(identities[2])
    assert denied.allowed is False
    assert denied.reason == "global_limit"
    assert denied.detail == GLOBAL_QUOTA_EXCEEDED
    assert (await service.remaining(identities[2])).remaining == 20


async def test_concurrent_requests_cannot_exceed_daily_limit(quota_factory, mongo_state):
    service, ids, collection = await quota_factory(
        quota_ip_daily_limit=0,
        quota_global_daily_limit=500,
    )
    identity = await make_identity(ids, "browser-concurrent")

    decisions = await asyncio.gather(*(service.reserve(identity) for _ in range(25)))

    allowed = [decision for decision in decisions if decision.allowed]
    denied = [decision for decision in decisions if not decision.allowed]
    assert len(allowed) == 20
    assert len(denied) == 5
    assert all(decision.reason == "user_limit" for decision in denied)
    assert sorted(decision.remaining for decision in allowed) == list(range(20))

    db = await mongo_state.get_db()
    doc = await db[collection].find_one(
        {"_id": {"$regex": "^u:2026-12-01:"}}
    )
    assert doc is not None
    assert doc["count"] == 20


async def test_refund_gives_a_slot_back(quota_factory):
    service, ids, _ = await quota_factory(quota_ip_daily_limit=0)
    identity = await make_identity(ids, "browser-refund")

    decisions = [await service.reserve(identity) for _ in range(20)]
    assert all(decision.allowed for decision in decisions)
    assert (await service.reserve(identity)).allowed is False

    await service.refund(decisions[-1])

    retried = await service.reserve(identity)
    assert retried.allowed is True
    assert retried.remaining == 0


async def test_fail_closed_by_default_and_optional_fail_open():
    class NoMongo:
        async def get_db(self):
            return None

    identity = ResolvedIdentity(
        client_id="browser-offline",
        ip="203.0.113.99",
        subject_key="cid:browser-offline",
        subject_hash="a" * 64,
        ip_hash="b" * 16,
    )

    closed = QuotaService(NoMongo(), settings)
    decision = await closed.reserve(identity)
    assert decision.allowed is False
    assert decision.reason == "unavailable"
    assert decision.detail and decision.detail.startswith("QUOTA_UNAVAILABLE")

    open_settings = replace(settings, quota_fail_mode="open")
    fail_open = QuotaService(NoMongo(), open_settings)
    decision = await fail_open.reserve(identity)
    assert decision.allowed is True
    assert decision.remaining == 20


async def test_raw_ip_and_client_id_are_never_persisted(quota_factory, mongo_state):
    service, ids, collection = await quota_factory(
        quota_ip_daily_limit=15,
        quota_global_daily_limit=500,
    )
    identity = await make_identity(ids, "browser-private-id", ip="203.0.113.77")

    assert (await service.reserve(identity)).allowed is True

    db = await mongo_state.get_db()
    documents = [doc async for doc in db[collection].find()]
    serialized = json.dumps(documents, default=str)
    assert "browser-private-id" not in serialized
    assert "203.0.113.77" not in serialized
    assert identity.subject_hash in serialized
    assert identity.ip_hash in serialized


async def test_ttl_indexes_are_created(mongo_state):
    await mongo_state.ensure_indexes()
    db = await mongo_state.get_db()

    quota_indexes = await db["quota_usage"].index_information()
    assert "quota_ttl" in quota_indexes
    assert quota_indexes["quota_ttl"]["expireAfterSeconds"] == 0
