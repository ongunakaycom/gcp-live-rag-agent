"""Cloudflare Workers AI chat completion helper (free tier, server-managed).

Uses the OpenAI-compatible Workers AI endpoint::

    POST /client/v4/accounts/{account_id}/ai/v1/chat/completions

The default model is ``@cf/openai/gpt-oss-20b`` (free Workers Free allocation,
10,000 Neurons/day shared with embeddings). Requests are plain HTTPS with
certificate verification, no Workers deployment required.
"""

from __future__ import annotations

from typing import Any

import requests

DEFAULT_CLOUDFLARE_CHAT_MODEL = "@cf/openai/gpt-oss-20b"
DEFAULT_CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_CHAT_MAX_TOKENS = 1024
DEFAULT_CHAT_TIMEOUT_SECONDS = 90


class CloudflareChatError(RuntimeError):
    """Provider error with HTTP status and daily-quota classification."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        daily_quota: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = status_code
        self.daily_quota = daily_quota


def is_daily_quota_error(message: Any) -> bool:
    """Return True when a Workers AI error indicates exhausted daily Neurons."""
    text = str(message or "").lower()
    if not text:
        return False
    if "daily" in text and (
        "limit" in text
        or "quota" in text
        or "allocation" in text
        or "exceed" in text
        or "exhaust" in text
    ):
        return True
    if "per day" in text or "free allocation" in text:
        return True
    if "neuron" in text and (
        "limit" in text or "exceed" in text or "quota" in text or "exhaust" in text
    ):
        return True
    return bool("quota" in text and "exceed" in text)


def _error_message(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    if isinstance(errors, list):
        messages: list[str] = []
        for item in errors:
            if isinstance(item, dict):
                message = item.get("message") or item.get("code")
                if message is not None:
                    messages.append(str(message))
            elif item:
                messages.append(str(item))
        if messages:
            return "; ".join(messages)
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    return None


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts).strip()
    return ""


def parse_chat_completion(payload: Any) -> str:
    """Extract assistant text from a Workers AI chat completion response."""
    if not isinstance(payload, dict):
        raise CloudflareChatError("Invalid JSON response from Cloudflare Workers AI.")
    if payload.get("success") is False:
        message = _error_message(payload) or "Cloudflare Workers AI request failed."
        raise CloudflareChatError(message, daily_quota=is_daily_quota_error(message))

    inner = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    choices = inner.get("choices")
    if not isinstance(choices, list) or not choices:
        raise CloudflareChatError(
            "Cloudflare Workers AI response did not include choices."
        )
    first = choices[0]
    if not isinstance(first, dict):
        raise CloudflareChatError(
            "Unexpected Cloudflare Workers AI choice structure."
        )
    message = first.get("message")
    if not isinstance(message, dict):
        raise CloudflareChatError(
            "Cloudflare Workers AI response did not include a message."
        )
    return _extract_text(message.get("content"))


def request_chat_completion(
    messages: list[dict[str, str]],
    *,
    account_id: str,
    api_token: str,
    model: str = DEFAULT_CLOUDFLARE_CHAT_MODEL,
    max_tokens: int = DEFAULT_CHAT_MAX_TOKENS,
    temperature: float = 0.3,
    reasoning_effort: str = "low",
    timeout: int = DEFAULT_CHAT_TIMEOUT_SECONDS,
    base_url: str = DEFAULT_CLOUDFLARE_API_BASE,
) -> str:
    """Call Workers AI chat completions and return the assistant's final text."""
    if not account_id or not api_token:
        raise CloudflareChatError(
            "Cloudflare credentials missing (set CLOUDFLARE_ACCOUNT_ID and "
            "CLOUDFLARE_API_TOKEN)."
        )
    if not messages:
        raise CloudflareChatError("Chat messages must not be empty.")

    url = f"{base_url.rstrip('/')}/accounts/{account_id}/ai/v1/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "max_tokens": max_tokens,
        "temperature": temperature,
        "reasoning_effort": reasoning_effort,
    }
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    response = requests.post(url, headers=headers, json=payload, timeout=timeout)
    status = int(getattr(response, "status_code", 0) or 0)
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 - handle non-JSON error bodies below
        data = None

    if status < 200 or status >= 300:
        message = _error_message(data)
        if not message:
            text = getattr(response, "text", "")
            message = text or f"Cloudflare Workers AI HTTP {status}"
        raise CloudflareChatError(
            message,
            status_code=status or None,
            daily_quota=status == 429 or is_daily_quota_error(message),
        )
    if data is None:
        raise CloudflareChatError(
            "Invalid JSON response from Cloudflare Workers AI.",
            status_code=status,
        )
    try:
        return parse_chat_completion(data)
    except CloudflareChatError as error:
        if error.status_code is None:
            error.status_code = status or None
            error.code = status or None
        raise
    except Exception as error:  # normalize provider parsing errors
        raise CloudflareChatError(
            f"Unexpected Cloudflare Workers AI response: {error}",
            status_code=status or None,
        ) from error
