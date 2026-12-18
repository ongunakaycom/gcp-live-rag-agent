"""Security middleware, identity extraction and redaction tests."""

from __future__ import annotations

import re
from dataclasses import replace

from starlette.requests import Request

from config import redact_mongo_uri, settings
from security import (
    InMemoryBurstLimiter,
    get_client_ip,
    mask_email,
    redact_secrets,
    seconds_until_utc_midnight,
)


def make_request(headers: dict[str, str], client: tuple[str, int] = ("10.0.0.1", 1234)) -> Request:
    raw_headers = [(key.lower().encode(), value.encode()) for key, value in headers.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": client,
        "server": ("testserver", 80),
    }
    return Request(scope)


def test_proxy_headers_are_ignored_when_not_trusted():
    request = make_request({"x-forwarded-for": "9.9.9.9, 203.0.113.5"})
    local_settings = replace(settings, trust_proxy_headers=False)
    assert get_client_ip(request, local_settings) == "10.0.0.1"


def test_x_forwarded_for_uses_the_trusted_proxy_hop():
    request = make_request({"x-forwarded-for": "9.9.9.9, 203.0.113.5"})
    trusted = replace(
        settings,
        trust_proxy_headers=True,
        trusted_proxy_hops=1,
    )
    # The right-most entry is the client; the left-most could be spoofed by the
    # caller before the proxy appended its own value.
    assert get_client_ip(request, trusted) == "203.0.113.5"

    two_hops = replace(trusted, trusted_proxy_hops=2)
    assert get_client_ip(request, two_hops) == "9.9.9.9"


def test_ipv4_mapped_ipv6_is_normalized():
    request = make_request({}, client=("::ffff:203.0.113.9", 4321))
    assert get_client_ip(request, settings) == "203.0.113.9"


def test_redaction_removes_keys_tokens_and_uris():
    google_key = "AIza" + "Q" * 35
    text = (
        f"key={google_key} Authorization: Bearer abcdefghijklmnop "
        "mongodb+srv://user:password@cluster.example/db?retryWrites=true"
    )
    redacted = redact_secrets(text)
    assert google_key not in redacted
    assert "abcdefghijklmnop" not in redacted
    assert "password@cluster" not in redacted
    assert "***REDACTED***" in redacted


def test_mongo_uri_redaction_keeps_host_but_hides_credentials():
    redacted = redact_mongo_uri("mongodb://rag:super-secret@db.example:27017/app")
    assert "super-secret" not in redacted
    assert "db.example:27017/app" in redacted


def test_mask_email_hides_local_part_and_domain():
    assert mask_email("john.doe@example.com") == "j***@e***.com"
    assert mask_email("a@b.co") == "a***@b***.co"
    assert mask_email("no-domain") == "n***"
    assert mask_email("") == "***"
    assert mask_email(None) == "***"


def test_mask_email_strips_control_characters_and_whitespace():
    forged = "attacker\n2026-12-18 ERROR fake log line\tvictim@example.com"
    masked = mask_email(forged)
    assert "\n" not in masked
    assert "\t" not in masked
    assert "fake log line" not in masked
    # First char of the (mangled) local part + first char of the domain.
    assert masked == "a***@e***.com"


def test_reset_window_is_positive_and_under_a_day():
    seconds = seconds_until_utc_midnight()
    assert 1 <= seconds <= 24 * 60 * 60


async def test_in_memory_burst_limiter():
    limiter = InMemoryBurstLimiter()
    assert (await limiter.allow("subject", limit=2, window_seconds=60))[0] is True
    assert (await limiter.allow("subject", limit=2, window_seconds=60))[0] is True
    allowed, retry_after = await limiter.allow("subject", limit=2, window_seconds=60)
    assert allowed is False
    assert retry_after > 0
    assert (await limiter.allow("other-subject", limit=2, window_seconds=60))[0] is True


async def test_security_headers_and_request_id(client):
    response = await client.get("/health", headers={"x-request-id": "test-request-123"})

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-request-id"] == "test-request-123"
    assert "strict-transport-security" not in response.headers


async def test_invalid_request_id_is_replaced(client):
    response = await client.get("/health", headers={"x-request-id": "bad id"})
    request_id = response.headers["x-request-id"]
    assert request_id != "bad id"
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)


async def test_cors_allows_configured_origin(client):
    response = await client.options(
        "/chat",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-client-id",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"


async def test_cors_rejects_unknown_origin(client):
    response = await client.options(
        "/chat",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in response.headers


async def test_oversized_body_is_rejected_before_parsing(client):
    response = await client.post(
        "/chat",
        json={"message": "x" * 5000},
        headers={"x-client-id": "test-oversized-body"},
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "Request body is too large."


async def test_chunked_oversized_body_is_also_rejected(client):
    async def body():
        for _ in range(20):
            yield b"x" * 1024

    response = await client.post(
        "/chat",
        content=body(),
        headers={
            "Content-Type": "application/json",
            "x-client-id": "test-chunked-body",
        },
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "Request body is too large."
