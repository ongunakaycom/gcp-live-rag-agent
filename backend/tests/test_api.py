"""API-level integration tests for the Cloudflare Workers AI, email-verified free tier.

Covers:
    * free daily quota enforcement and refund-on-failure
    * per-client-id quota isolation
    * email-verification gating (403 EMAIL_NOT_VERIFIED)
    * error redaction (leaked keys never surface in responses)
    * missing Cloudflare credentials -> 503
    * per-process burst limiting
    * health / quota surface
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from conftest import new_client_id

from security import hash_password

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


async def test_free_tier_allows_exactly_twenty_questions(client, fake_agent):
    headers = await authenticated_client(client)
    client_id = new_client_id()

    for expected_remaining in range(19, -1, -1):
        response = await client.post(
            "/chat",
            json={"message": "How do I deploy to Cloud Run?"},
            headers={**headers, "x-client-id": client_id},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["mode"] == "free"
        assert body["model"] == "@cf/openai/gpt-oss-20b"
        assert body["remaining_free_queries"] == expected_remaining
        assert response.headers["x-ratelimit-limit"] == "20"
        assert response.headers["x-ratelimit-remaining"] == str(expected_remaining)
        assert response.headers["x-ratelimit-reset"].isdigit()

    twenty_first = await client.post(
        "/chat",
        json={"message": "One more question"},
        headers={**headers, "x-client-id": client_id},
    )
    assert twenty_first.status_code == 429
    assert twenty_first.json()["detail"].startswith("USER_QUOTA_EXCEEDED")
    assert int(twenty_first.headers["retry-after"]) > 0
    assert twenty_first.headers["x-ratelimit-remaining"] == "0"
    assert len(fake_agent) == 20


async def test_different_browsers_have_independent_quotas(client, fake_agent):
    headers_first = await authenticated_client(client, email="one@example.com")
    headers_second = await authenticated_client(client, email="two@example.com")
    first = new_client_id()
    second = new_client_id()

    for _ in range(20):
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
    assert second_response.json()["remaining_free_queries"] == 19


async def test_quota_endpoint_reports_remaining_without_consuming(client, fake_agent):
    headers = await authenticated_client(client)
    client_id = new_client_id()

    initial = await client.get("/quota", headers={"x-client-id": client_id})
    assert initial.status_code == 200
    assert initial.json() == {
        "available": True,
        "limit": 20,
        "remaining": 20,
        "resets_at": initial.json()["resets_at"],
    }

    await client.post(
        "/chat", json={"message": "hello"}, headers={**headers, "x-client-id": client_id}
    )

    after = await client.get("/quota", headers={"x-client-id": client_id})
    assert after.status_code == 200
    assert after.json()["remaining"] == 19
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
    assert quota.json()["remaining"] == 20


# ---------------------------------------------------------------------------
# Configuration / availability
# ---------------------------------------------------------------------------


async def test_missing_cloudflare_credentials_return_503(client, monkeypatch):
    headers = await authenticated_client(client)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    response = await client.post(
        "/chat", json={"message": "hello"}, headers={**headers, "x-client-id": new_client_id()}
    )
    assert response.status_code == 503
    assert response.json()["detail"].startswith("FREE_TIER_UNAVAILABLE")


async def test_cloudflare_daily_quota_returns_503_and_refunds(client, monkeypatch):
    import main
    from chat_llm import CloudflareChatError

    async def exhausted_agent(message: str, api_key: str, model_id: str) -> str:
        raise CloudflareChatError(
            "You have exceeded the daily free allocation of 10,000 Neurons.",
            status_code=429,
            daily_quota=True,
        )

    monkeypatch.setattr(main, "_run_agent", exhausted_agent)
    headers = await authenticated_client(client)
    client_id = new_client_id()
    response = await client.post(
        "/chat", json={"message": "hello"}, headers={**headers, "x-client-id": client_id}
    )
    assert response.status_code == 503
    assert response.json()["detail"].startswith("FREE_TIER_QUOTA_EXHAUSTED")

    quota = await client.get("/quota", headers={"x-client-id": client_id})
    assert quota.json()["remaining"] == 20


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


# ---------------------------------------------------------------------------
# Verification token flow (single-use, time-limited)
# ---------------------------------------------------------------------------


def _capture_verification_token(monkeypatch):
    """Monkeypatch the mailer so the server-generated verification token is
    captured and returned to the test (it is never exposed by the API).

    ``send_verification_email`` is a plain (non-async) function called without
    ``await`` in ``main``, so the fake must be sync too.
    """
    captured: dict[str, str] = {}

    def fake_send(
        *,
        to_email: str,
        verification_token: str,
        frontend_url: str,
        settings,
    ) -> bool:
        captured["token"] = verification_token
        return True

    monkeypatch.setattr("main.send_verification_email", fake_send)
    return captured


async def test_valid_verification_token_marks_account_verified_and_is_single_use(
    client, monkeypatch
):
    captured = _capture_verification_token(monkeypatch)

    signup = await client.post(
        "/auth/signup", json={"email": "verify@example.com", "password": "password123"}
    )
    assert signup.status_code == 200, signup.text
    token = captured.get("token")
    assert token, "verification token should have been generated"

    # First verification succeeds.
    verified = await client.get(f"/auth/verify?token={token}")
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "verified"

    # Reusing the same token is rejected (single-use).
    reused = await client.get(f"/auth/verify?token={token}")
    assert reused.status_code == 400
    assert reused.json()["detail"].startswith("Invalid or expired")

    # The account can now log in.
    login = await client.post(
        "/auth/login", json={"email": "verify@example.com", "password": "password123"}
    )
    assert login.status_code == 200, login.text


async def test_expired_verification_token_is_rejected(client):
    import main
    from security import USERS_COLLECTION

    db = await main.mongo_state.get_db()

    token = "expired-token"
    now = datetime.now(UTC)
    expired_at = now - timedelta(seconds=60)
    await db[USERS_COLLECTION].insert_one(
        {
            "email": "expired@example.com",
            "password_hash": hash_password("password123"),
            "email_verified": False,
            "verification_token_hash": hash_password(token),
            "verification_token_expires_at": expired_at,
            "created_at": now,
        }
    )

    response = await client.get(f"/auth/verify?token={token}")
    assert response.status_code == 400
    assert response.json()["detail"].startswith("Invalid or expired")


# ---------------------------------------------------------------------------
# Resend verification (cooldown + SMTP failure handling)
# ---------------------------------------------------------------------------


async def test_resend_verification_rate_limited(client, monkeypatch):
    _capture_verification_token(monkeypatch)  # make send return True

    await client.post(
        "/auth/signup", json={"email": "resend@example.com", "password": "password123"}
    )

    # First resend after signup is allowed (no last_sent_at yet).
    first = await client.post(
        "/auth/resend-verification", json={"email": "resend@example.com"}
    )
    assert first.status_code == 200, first.text

    # Immediate second resend is rate limited.
    second = await client.post(
        "/auth/resend-verification", json={"email": "resend@example.com"}
    )
    assert second.status_code == 429, second.text
    assert second.json()["detail"] == "VERIFICATION_RESEND_RATE_LIMITED"
    assert "retry-after" in second.headers
    assert int(second.headers["retry-after"]) > 0


async def test_resend_verification_when_smtp_unconfigured_returns_502(client):
    # conftest does not set SMTP_USER/SMTP_APP_PASSWORD, so delivery fails.
    await client.post(
        "/auth/signup", json={"email": "smtp@example.com", "password": "password123"}
    )
    response = await client.post(
        "/auth/resend-verification", json={"email": "smtp@example.com"}
    )
    assert response.status_code == 502, response.text


# ---------------------------------------------------------------------------
# Auth gating
# ---------------------------------------------------------------------------


async def test_unauthenticated_chat_is_rejected(client):
    response = await client.post(
        "/chat",
        json={"message": "hello"},
        headers={"x-client-id": new_client_id()},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


# ---------------------------------------------------------------------------
# Google Sign-In (POST /auth/google)
# ---------------------------------------------------------------------------

GOOGLE_SUB = "1122334455"
GOOGLE_EMAIL = "google.user@example.com"


def _fake_idinfo(
    sub: str = GOOGLE_SUB,
    email: str = GOOGLE_EMAIL,
    verified: bool = True,
    iss: str = "accounts.google.com",
) -> dict:
    return {"sub": sub, "email": email, "email_verified": verified, "iss": iss}


def _fake_verify_oauth2_token(credential: str, request, audience=None) -> dict:
    """Stand-in for ``google.oauth2.id_token.verify_oauth2_token`` (called sync)."""
    return _fake_idinfo()


async def _insert_user(
    db,
    email: str,
    google_sub: str | None = None,
    password_hash=None,
    verified: bool = False,
    provider: str = "email",
) -> str:
    from security import USERS_COLLECTION

    doc = {
        "email": email,
        "auth_provider": provider,
        "password_hash": password_hash,
        "email_verified": verified,
        "created_at": datetime.now(UTC),
    }
    if google_sub is not None:
        doc["google_sub"] = google_sub
    if not verified:
        doc["verification_token_hash"] = "some-token-hash"
        doc["verification_token_expires_at"] = datetime.now(UTC) + timedelta(days=1)
    result = await db[USERS_COLLECTION].insert_one(doc)
    return str(result.inserted_id)


async def test_google_signup_creates_new_verified_user(client, monkeypatch):
    """Brand-new Google user -> created with email_verified=True, valid JWT,
    no verification email required."""
    monkeypatch.setattr("main.id_token.verify_oauth2_token", _fake_verify_oauth2_token)
    resp = await client.post("/auth/google", json={"credential": "fake.credential"})
    assert resp.status_code == 200, resp.text
    assert "access_token" in resp.json()

    import main
    from security import USERS_COLLECTION

    db = await main.mongo_state.get_db()
    user = await db[USERS_COLLECTION].find_one({"email": GOOGLE_EMAIL})
    assert user is not None
    assert user["google_sub"] == GOOGLE_SUB
    assert user["auth_provider"] == "google"
    assert user["password_hash"] is None
    assert user["email_verified"] is True


async def test_google_login_existing_google_sub(client, monkeypatch):
    """Existing Google-linked account -> logs in again, stays verified, no
    password_hash added."""
    monkeypatch.setattr("main.id_token.verify_oauth2_token", _fake_verify_oauth2_token)
    import main
    from security import USERS_COLLECTION

    db = await main.mongo_state.get_db()
    await _insert_user(db, GOOGLE_EMAIL, google_sub=GOOGLE_SUB, verified=True, provider="google")

    resp1 = await client.post("/auth/google", json={"credential": "fake.credential"})
    assert resp1.status_code == 200, resp1.text
    resp2 = await client.post("/auth/google", json={"credential": "fake.credential"})
    assert resp2.status_code == 200, resp2.text

    user = await db[USERS_COLLECTION].find_one({"email": GOOGLE_EMAIL})
    assert user["password_hash"] is None
    assert user["email_verified"] is True


async def test_google_links_existing_email_account(client, monkeypatch):
    """Existing unverified email/password user -> upgraded to verified,
    google_sub linked, password_hash kept, pending verification tokens cleared."""
    monkeypatch.setattr("main.id_token.verify_oauth2_token", _fake_verify_oauth2_token)
    import main
    from security import USERS_COLLECTION, hash_password

    db = await main.mongo_state.get_db()
    await _insert_user(db, GOOGLE_EMAIL, password_hash=hash_password("password123"), verified=False)

    resp = await client.post("/auth/google", json={"credential": "fake.credential"})
    assert resp.status_code == 200, resp.text
    assert "access_token" in resp.json()

    user = await db[USERS_COLLECTION].find_one({"email": GOOGLE_EMAIL})
    assert user["google_sub"] == GOOGLE_SUB
    assert user["email_verified"] is True
    assert user["password_hash"] is not None
    assert user.get("verification_token_hash") is None
    assert user.get("verification_token_expires_at") is None


async def test_google_email_not_verified(client, monkeypatch):
    """Google account with email_verified=False -> 403 GOOGLE_EMAIL_NOT_VERIFIED."""

    def unverified(credential: str, request, audience=None) -> dict:
        return _fake_idinfo(verified=False)

    monkeypatch.setattr("main.id_token.verify_oauth2_token", unverified)
    resp = await client.post("/auth/google", json={"credential": "fake.credential"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "GOOGLE_EMAIL_NOT_VERIFIED"


async def test_google_invalid_token(client, monkeypatch):
    """Invalid/malformed token -> 401 Invalid Google credential."""

    def boom(credential: str, request, audience=None) -> dict:
        raise ValueError("bad token")

    monkeypatch.setattr("main.id_token.verify_oauth2_token", boom)
    resp = await client.post("/auth/google", json={"credential": "definitely-not-a-token"})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid Google credential"


async def test_google_not_configured_returns_503(client, monkeypatch):
    """Missing GOOGLE_CLIENT_ID -> 503 GOOGLE_AUTH_NOT_CONFIGURED."""
    import main

    monkeypatch.setattr(
        "main.settings",
        replace(main.settings, google_client_id=""),
    )
    resp = await client.post("/auth/google", json={"credential": "fake.credential"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == "GOOGLE_AUTH_NOT_CONFIGURED"


async def test_login_rejects_password_hash_none(client):
    """Google-only account (password_hash is None) calling /auth/login -> clean
    401 without a TypeError from bcrypt."""
    import main
    from security import USERS_COLLECTION

    db = await main.mongo_state.get_db()
    await db[USERS_COLLECTION].insert_one(
        {
            "email": GOOGLE_EMAIL,
            "google_sub": GOOGLE_SUB,
            "auth_provider": "google",
            "password_hash": None,
            "email_verified": True,
            "created_at": datetime.now(UTC),
        }
    )

    resp = await client.post(
        "/auth/login", json={"email": GOOGLE_EMAIL, "password": "anything"}
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid credentials"
