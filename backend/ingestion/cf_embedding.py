"""Cloudflare Workers AI embeddings helper (shared by sync + live RAG queries).

Uses ``@cf/google/embeddinggemma-2`` on the Workers AI free allocation
(10,000 Neurons/day, no billing required). Output vectors are 768-dimensional
by default, matching the existing Firestore vector index.

Model docs: https://developers.cloudflare.com/workers-ai/models/embeddinggemma-2/

Task prefixes (required for best retrieval quality):
    documents: ``title: <page title> | text: <chunk>``
    queries:   ``task: search result | query: <query>``
"""

from __future__ import annotations

from typing import Any

DEFAULT_CLOUDFLARE_MODEL = "@cf/google/embeddinggemma-2"
DEFAULT_CLOUDFLARE_DIMENSIONS = 768
DEFAULT_CLOUDFLARE_BASE_URL = "https://api.cloudflare.com/client/v4"
DEFAULT_CLOUDFLARE_TIMEOUT = 30


class CloudflareEmbeddingError(Exception):
    """Provider error with HTTP status code for retry classification."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = status_code


def format_document_input(title: str, text: str) -> str:
    clean_title = " ".join((title or "none").split()) or "none"
    return f"title: {clean_title} | text: {text}"


def format_query_input(query: str) -> str:
    return f"task: search result | query: {query}"


def _error_message(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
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
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    return None


def _coerce_vector(item: Any) -> list[float]:
    if isinstance(item, dict):
        if "embedding" in item:
            raw = item["embedding"]
        elif "values" in item:
            raw = item["values"]
        elif "data" in item:
            raw = item["data"]
        else:
            raise ValueError("embedding object has no vector field")
    else:
        raw = item
    if not isinstance(raw, (list, tuple)):
        raise TypeError("embedding is not an array")
    return [float(value) for value in raw]


def parse_embeddings(
    payload: Any,
    *,
    expected_count: int | None = None,
    expected_dimensions: int | None = None,
) -> list[list[float]]:
    """Extract embedding vectors from Cloudflare Workers AI response shapes."""
    if not isinstance(payload, dict):
        raise CloudflareEmbeddingError("Invalid JSON response from Cloudflare Workers AI.")
    if payload.get("success") is False:
        raise CloudflareEmbeddingError(
            _error_message(payload) or "Cloudflare Workers AI request failed."
        )

    inner = payload.get("result", payload)
    if not isinstance(inner, dict):
        raise CloudflareEmbeddingError(
            "Unexpected Cloudflare Workers AI response structure."
        )
    raw_items = inner.get("data")
    if raw_items is None:
        raw_items = inner.get("embeddings")
    if not isinstance(raw_items, list):
        raise CloudflareEmbeddingError(
            "Cloudflare Workers AI response did not include embeddings."
        )

    vectors = [_coerce_vector(item) for item in raw_items]
    if expected_count is not None and len(vectors) != expected_count:
        raise CloudflareEmbeddingError(
            f"Expected {expected_count} embedding(s), received {len(vectors)}."
        )
    if expected_dimensions is not None:
        for vector in vectors:
            if len(vector) != expected_dimensions:
                raise CloudflareEmbeddingError(
                    "Embedding dimension mismatch: expected "
                    f"{expected_dimensions}, received {len(vector)}."
                )
    return vectors


def request_embeddings(
    session: Any,
    *,
    account_id: str,
    api_token: str,
    model: str = DEFAULT_CLOUDFLARE_MODEL,
    inputs: list[str],
    dimensions: int = DEFAULT_CLOUDFLARE_DIMENSIONS,
    timeout: int = DEFAULT_CLOUDFLARE_TIMEOUT,
    base_url: str = DEFAULT_CLOUDFLARE_BASE_URL,
) -> list[list[float]]:
    """Call Cloudflare Workers AI ``/ai/run/<model>`` for a batch of inputs."""
    if not inputs:
        return []
    if not account_id or not api_token:
        raise CloudflareEmbeddingError(
            "Cloudflare credentials missing (set CLOUDFLARE_ACCOUNT_ID and "
            "CLOUDFLARE_API_TOKEN)."
        )

    url = f"{base_url.rstrip('/')}/accounts/{account_id}/ai/run/{model}"
    payload: dict[str, Any] = {"input": list(inputs)}
    if dimensions != DEFAULT_CLOUDFLARE_DIMENSIONS:
        payload["dimensions"] = dimensions
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    response = session.post(url, headers=headers, json=payload, timeout=timeout)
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
        raise CloudflareEmbeddingError(message, status_code=status or None)
    if data is None:
        raise CloudflareEmbeddingError(
            "Invalid JSON response from Cloudflare Workers AI.",
            status_code=status,
        )
    if isinstance(data, dict) and data.get("success") is False:
        raise CloudflareEmbeddingError(
            _error_message(data) or "Cloudflare Workers AI request failed.",
            status_code=status,
        )
    try:
        return parse_embeddings(
            data,
            expected_count=len(inputs),
            expected_dimensions=dimensions,
        )
    except CloudflareEmbeddingError:
        raise
    except Exception as error:  # normalize provider parsing errors
        raise CloudflareEmbeddingError(
            f"Unexpected Cloudflare Workers AI response: {error}",
            status_code=status or None,
        ) from error
