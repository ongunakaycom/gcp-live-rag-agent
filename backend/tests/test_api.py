"""API-level integration tests for the Groq-based, email-verified free tier.

Covers:
    * free daily quota enforcement and refund-on-failure
    * per-client-id quota isolation
    * email-verification gating (403 EMAIL_NOT_VERIFIED)
    * error redaction (leaked keys never surface in responses)
    * missing Groq key -> 503
    * per-process burst limiting
    * health / quota surface
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from conftest import new_client_id


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


async def authenticated_client(client, email: str = "user@example.com", password: str = "password123") -> dict:
    """Signup, mark the account verified directly in MongoDB (bypassing the
    email flow, whose token is never returned by the API), then log in and
    return bearer auth headers."""
    import main
    from security import USERS_COLLECTION

    await client.post("/auth/signup", json={"email": email, "password": password})
    db = await main.mongo_state.get_db()
    await db[USERS_COLLECTION].update_one(
        {"email": email},
        {
            "$set": {"email_verified": True},
            "$unset": {"verification_token_hash": "", "verification_token_expires_at": ""},
        },
    )
    resp = await client.post("/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Free tier quota
# ---------------------------------------------------------------------------


async def test_free_tier_allows_exactly_three_questions(client, fake_agent):
    headers = await authenticated_client(client)
    client_id = new_client_id()

    for expected_remaining in (2, 1, 0):
        response = await client.post(
            "/chat",
            json={"message": "How do I deploy to Cloud Run?"},
            headers={**headers, "x-client-id": client_id},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["mode"] == "free"
        assert body["remaining_free_queries"] == expected_remaining
        assert response.headers["x-ratelimit-limit"] == "3"
        assert response.headers["x-ratelimit-remaining"] == str(expected_remaining)
        assert response.headers["x-ratelimit-reset"].isdigit()

    fourth = await client.post(
        "/chat",
        json={"message": "One more question"},
        headers={**headers, "x-client-id": client_id},
    )
    assert fourth.status_code == 429
    assert fourth.json()["detail"].startswith("USER_QUOTA_EXCEEDED")
    assert int(fourth.headers["retry-after"]) > 0
    assert fourth.headers["x-ratelimit-remaining"] == "0"
    assert len(fake_agent) == 3


async def test_different_browsers_have_independent_quotas(client, fake_agent):
    headers_first = await authenticated_client(client, email="one@example.com")
    headers_second = await authenticated_client(client, email="two@example.com")
    first = new_client_id()
    second = new_client_id()

    for _ in range(3):
        assert (
            await client.post(
                "/chat", json={"message": "hello"}, headers={**headers_first, "x-client-id": first}
            )
        ).status_code == 200
    assert (
        await client.post(
            "/chat", json={"message": "hello"}, headers={**headers_first, "x-client-id": first}
        )
    ).status_code == 429

    second_response = await client.post(
        "/chat", json={"message": "hello"}, headers={**headers_second, "x-client-id": second}
    )
    assert second_response.status_code == 200
    assert second_response.json()["remaining_free_queries"] == 2


async def test_quota_endpoint_reports_remaining_without_consuming(client, fake_agent):
    headers = await authenticated_client(client)
    client_id = new_client_id()

    initial = await client.get("/quota", headers={"x-client-id": client_id})
    assert initial.status_code == 200
    assert initial.json() == {
        "available": True,
        "limit": 3,
        "remaining": 3,
        "resets_at": initial.json()["resets_at"],
    }

    await client.post(
        "/chat", json={"message": "hello"}, headers={**headers, "x-client-id": client_id}
    )

    after = await client.get("/quota", headers={"x-client-id": client_id})
    assert after.status_code == 200
    assert after.json()["remaining"] == 2
    assert len(fake_agent) == 1


# ---------------------------------------------------------------------------
# Email verification gating
# ---------------------------------------------------------------------------


async def test_signup_creates_unverified_user(client):
    response = await client.post(
        "/auth/signup", json={"email": "new@example.com", "password": "password123"}
    )
    assert response.status_code == 200, response.text

    # Login must be blocked until the email is verified.
    login = await client.post(
        "/auth/login", json={"email": "new@example.com", "password": "password123"}
    )
    assert login.status_code == 403
    assert login.json()["detail"] == "EMAIL_NOT_VERIFIED"


async def test_unverified_user_cannot_chat(client, fake_agent):
    # Sign up (account is created unverified). Signup issues an access token,
    # but email_verified=False, so authenticated access must be blocked.
    signup_resp = await client.post(
        "/auth/signup",
        json={"email": "unverified@example.com", "password": "password123"},
    )
    assert signup_resp.status_code == 200, signup_resp.text
    token = signup_resp.json()["access_token"]

    # /me confirms the account is not verified.
    me_resp = await client.get(
        "/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["email_verified"] is False

    # /chat is gated: 403 EMAIL_NOT_VERIFIED for unverified users and the
    # agent is never invoked.
    chat_resp = await client.post(
        "/chat",
        json={"message": "hello"},
        headers={
            "Authorization": f"Bearer {token}",
            "x-client-id": new_client_id(),
        },
    )
    assert chat_resp.status_code == 403
    assert chat_resp.json()["detail"] == "EMAIL_NOT_VERIFIED"
    assert len(fake_agent) == 0


# ---------------------------------------------------------------------------
# Error hygiene
# ---------------------------------------------------------------------------


async def test_agent_errors_are_redacted(client, monkeypatch):
    import main

    leaked_key = "AIza" + "Z" * 35

    async def failing_agent(message: str, api_key: str, model_id: str) -> str:
        raise RuntimeError(f"upstream rejected {leaked_key} with a stack trace")

    monkeypatch.setattr(main, "_run_agent", failing_agent)
    headers = await authenticated_client(client)

    response = await client.post(
        "/chat",
        json={"message": "hello"},
        headers={**headers, "x-client-id": new_client_id()},
    )
    assert response.status_code == 502
    assert leaked_key not in response.text
    assert "Reference:" in response.json()["detail"]
    assert response.headers["x-request-id"]


async def test_free_quota_is_refunded_when_agent_fails(client, monkeypatch):
    import main

    async def failing_agent(message: str, api_key: str, model_id: str) -> str:
        raise RuntimeError("temporary upstream failure")

    monkeypatch.setattr(main, "_run_agent", failing_agent)
    headers = await authenticated_client(client)
    client_id = new_client_id()

    response = await client.post(
        "/chat", json={"message": "hello"}, headers={**headers, "x-client-id": client_id}
    )
    assert response.status_code == 502

    quota = await client.get("/quota", headers={"x-client-id": client_id})
    assert quota.json()["remaining"] == 3


# ---------------------------------------------------------------------------
# Configuration / availability
# ---------------------------------------------------------------------------


async def test_missing_groq_key_returns_503(client, monkeypatch):
    headers = await authenticated_client(client)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    response = await client.post(
        "/chat", json={"message": "hello"}, headers={**headers, "x-client-id": new_client_id()}
    )
    assert response.status_code == 503
    assert response.json()["detail"].startswith("FREE_TIER_UNAVAILABLE")


# ---------------------------------------------------------------------------
# Burst limiting
# ---------------------------------------------------------------------------


async def test_per_process_burst_limit(client, fake_agent, monkeypatch):
    import main

    monkeypatch.setattr(
        main, "settings", replace(main.settings, chat_burst_limit=2)
    )
    headers = await authenticated_client(client)
    client_id = new_client_id()

    for _ in range(2):
        response = await client.post(
            "/chat",
            json={"message": "hello"},
            headers={**headers, "x-client-id": client_id},
        )
        assert response.status_code == 200

    third = await client.post(
        "/chat",
        json={"message": "hello"},
        headers={**headers, "x-client-id": client_id},
    )
    assert third.status_code == 429
    assert third.json()["detail"].startswith("RATE_LIMITED")
    assert int(third.headers["retry-after"]) > 0


# ---------------------------------------------------------------------------
# Client id validation
# ---------------------------------------------------------------------------


async def test_invalid_client_id_is_rejected(client):
    response = await client.get("/quota", headers={"x-client-id": "bad id with spaces"})
    assert response.status_code == 400
    assert response.json()["detail"].startswith("INVALID_CLIENT_ID")


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


async def test_health_reports_security_dependencies(client):
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["mongodb"] == "ok"
    assert body["quota"] == "enforced"
