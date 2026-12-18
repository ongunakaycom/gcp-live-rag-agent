"""Tests for the Cloudflare Workers AI chat completion helper."""

from __future__ import annotations

from typing import Any

import pytest

import chat_llm
import main
from chat_llm import (
    CloudflareChatError,
    is_daily_quota_error,
    parse_chat_completion,
    request_chat_completion,
)
from security import redact_secrets


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = payload if isinstance(payload, str) else ""

    def json(self) -> Any:
        if isinstance(self._payload, str):
            raise TypeError("not json")
        return self._payload


def completion_payload(content: str = "Hello!") -> dict[str, Any]:
    return {
        "id": "id-1",
        "model": "@cf/openai/gpt-oss-20b",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}}
        ],
    }


def test_request_chat_completion_builds_cloudflare_request(monkeypatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        calls.append({"url": url, **kwargs})
        return FakeResponse(completion_payload("Use `gcloud run deploy`."))

    monkeypatch.setattr(chat_llm.requests, "post", fake_post)
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "question"},
    ]
    text = request_chat_completion(
        messages,
        account_id="acct-1",
        api_token="cfut_secret_token_value",
        model="@cf/openai/gpt-oss-20b",
        max_tokens=512,
    )

    assert text == "Use `gcloud run deploy`."
    assert len(calls) == 1
    call = calls[0]
    assert (
        call["url"]
        == "https://api.cloudflare.com/client/v4/accounts/acct-1/ai/v1/chat/completions"
    )
    assert call["headers"]["Authorization"] == "Bearer cfut_secret_token_value"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["json"]["model"] == "@cf/openai/gpt-oss-20b"
    assert call["json"]["messages"] == messages
    assert call["json"]["max_tokens"] == 512
    assert call["json"]["reasoning_effort"] == "low"
    assert call["timeout"] == 90


def test_request_chat_completion_requires_credentials() -> None:
    with pytest.raises(CloudflareChatError):
        request_chat_completion(
            [{"role": "user", "content": "hi"}],
            account_id="",
            api_token="token",
        )
    with pytest.raises(CloudflareChatError):
        request_chat_completion(
            [{"role": "user", "content": "hi"}],
            account_id="acct",
            api_token="",
        )


def test_request_chat_completion_surfaces_http_errors(monkeypatch) -> None:
    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        return FakeResponse(
            {
                "success": False,
                "errors": [{"message": "Authentication error"}],
            },
            status_code=401,
        )

    monkeypatch.setattr(chat_llm.requests, "post", fake_post)
    with pytest.raises(CloudflareChatError) as excinfo:
        request_chat_completion(
            [{"role": "user", "content": "hi"}],
            account_id="acct",
            api_token="token",
        )
    assert excinfo.value.status_code == 401
    assert "Authentication error" in str(excinfo.value)
    assert excinfo.value.daily_quota is False


def test_request_chat_completion_flags_429_daily_quota(monkeypatch) -> None:
    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        return FakeResponse(
            {
                "success": False,
                "errors": [
                    {
                        "message": "You have exceeded the daily free allocation of 10,000 Neurons."
                    }
                ],
            },
            status_code=429,
        )

    monkeypatch.setattr(chat_llm.requests, "post", fake_post)
    with pytest.raises(CloudflareChatError) as excinfo:
        request_chat_completion(
            [{"role": "user", "content": "hi"}],
            account_id="acct",
            api_token="token",
        )
    assert excinfo.value.daily_quota is True
    assert excinfo.value.status_code == 429


def test_parse_chat_completion_accepts_native_result_wrapper() -> None:
    payload = {"success": True, "result": completion_payload("Grounded answer")}
    assert parse_chat_completion(payload) == "Grounded answer"


def test_parse_chat_completion_supports_content_parts() -> None:
    payload = completion_payload([{"type": "text", "text": "Part one. "}, {"text": "Part two."}])
    assert parse_chat_completion(payload) == "Part one. Part two."


def test_parse_chat_completion_rejects_malformed_shapes() -> None:
    with pytest.raises(CloudflareChatError):
        parse_chat_completion("not a dict")
    with pytest.raises(CloudflareChatError):
        parse_chat_completion({"success": False, "errors": [{"message": "bad"}]})
    with pytest.raises(CloudflareChatError):
        parse_chat_completion({"choices": []})


@pytest.mark.parametrize(
    "message",
    [
        "You have exceeded the daily free allocation of 10,000 Neurons.",
        "Daily request limit exceeded",
        "Daily quota reached, reset at 00:00 UTC",
        "Free allocation exceeded for today",
        "Neurons limit exceeded",
        "Quota exceeded",
    ],
)
def test_is_daily_quota_error_matches_quota_messages(message: str) -> None:
    assert is_daily_quota_error(message) is True


@pytest.mark.parametrize(
    "message",
    ["Authentication error", "Rate limit exceeded, retry later", "Bad request", ""],
)
def test_is_daily_quota_error_ignores_transient_errors(message: str) -> None:
    assert is_daily_quota_error(message) is False


async def test_run_agent_uses_cloudflare_chat_helper(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(messages, **kwargs):
        captured["messages"] = messages
        captured.update(kwargs)
        return "Test reply"

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setattr(main, "request_chat_completion", fake_request)
    reply = await main._run_agent("How do I deploy?", "tok-123", "@cf/openai/gpt-oss-20b")

    assert reply == "Test reply"
    assert captured["account_id"] == "acct-123"
    assert captured["api_token"] == "tok-123"
    assert captured["model"] == "@cf/openai/gpt-oss-20b"
    assert captured["max_tokens"] == 1024
    assert captured["messages"][0]["role"] == "system"
    assert captured["messages"][1] == {"role": "user", "content": "How do I deploy?"}


async def test_run_agent_requires_cloudflare_account_id(monkeypatch) -> None:
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    with pytest.raises(CloudflareChatError):
        await main._run_agent("hello", "token", "@cf/openai/gpt-oss-20b")


def test_cloudflare_tokens_are_redacted() -> None:
    token = "cfut_" + "A" * 30
    redacted = redact_secrets(f"provider failed with {token}")
    assert token not in redacted
    assert "REDACTED" in redacted
