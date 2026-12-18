"""Unit tests for Cloudflare-backed query embeddings in the RAG tool."""

from __future__ import annotations

from typing import Any

from agent import rag_tool
from ingestion.cf_embedding import CloudflareEmbeddingError


class FakeResponse:
    status_code = 200
    text = ""

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class FakeSession:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        return FakeResponse(self.payload)


def test_embed_query_uses_cloudflare_embeddinggemma(monkeypatch: Any) -> None:
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    vector = [0.25, 0.5, 0.75] + [0.0] * 765
    session = FakeSession(
        {"result": {"data": [{"embedding": vector}]}, "success": True}
    )
    monkeypatch.setattr(rag_tool.requests, "Session", lambda: session)

    values = rag_tool.embed_query("how do I deploy to Cloud Run?")

    assert values == vector
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"] == (
        "https://api.cloudflare.com/client/v4/accounts/test-account/"
        "ai/run/@cf/google/embeddinggemma-2"
    )
    assert call["headers"]["Authorization"] == "Bearer test-token"
    payload = call["json"]
    assert payload["input"] == [
        "task: search result | query: how do I deploy to Cloud Run?"
    ]
    assert "dimensions" not in payload  # 768 is the model default

    # Missing credentials produce a clear error before any network call.
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN")
    try:
        rag_tool.embed_query("question")
    except RuntimeError as error:
        assert "CLOUDFLARE_ACCOUNT_ID" in str(error)
    else:
        raise AssertionError("expected missing credentials error")

    # Sanity: the parsers reject bogus payloads rather than returning junk.
    bad_session = FakeSession({"success": False, "errors": [{"message": "bad"}]})
    monkeypatch.setattr(rag_tool.requests, "Session", lambda: bad_session)
    try:
        rag_tool.embed_query("question", account_id="a", api_token="t")
    except CloudflareEmbeddingError as error:
        assert "bad" in str(error)
    else:
        raise AssertionError("expected provider error")
