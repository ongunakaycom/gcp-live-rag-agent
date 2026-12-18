"""Unit tests for the quota-budgeted, incremental ingestion pipeline.

All Firestore and Gemini interactions are mocked; no network or GCP access is
required.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

from ingestion import update_docs


class FakeSnapshot:
    def __init__(self, doc_id: str, data: dict[str, Any]) -> None:
        self.id = doc_id
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class FakeQuery:
    def __init__(
        self, collection: FakeCollection, filters: list[tuple[str, Any]] | None = None
    ) -> None:
        self._collection = collection
        self._filters = list(filters or [])

    def where(self, field: str, op: str, value: Any) -> FakeQuery:
        assert op == "=="
        return FakeQuery(self._collection, [*self._filters, (field, value)])

    def stream(self) -> list[FakeSnapshot]:
        results: list[FakeSnapshot] = []
        for doc_id, data in list(self._collection.docs.items()):
            if all(data.get(field) == value for field, value in self._filters):
                results.append(FakeSnapshot(doc_id, data))
        return results


class FakeDocumentRef:
    def __init__(self, collection: FakeCollection, doc_id: str) -> None:
        self._collection = collection
        self.id = doc_id

    def set(self, data: dict[str, Any], merge: bool = False) -> None:
        if merge and self.id in self._collection.docs:
            merged = dict(self._collection.docs[self.id])
            merged.update(data)
            self._collection.docs[self.id] = merged
        else:
            self._collection.docs[self.id] = dict(data)

    def delete(self) -> None:
        self._collection.docs.pop(self.id, None)


class FakeCollection(FakeQuery):
    def __init__(self, name: str) -> None:
        self.name = name
        self.docs: dict[str, dict[str, Any]] = {}
        super().__init__(self)

    def document(self, doc_id: str) -> FakeDocumentRef:
        return FakeDocumentRef(self, doc_id)


class FakeFirestore:
    def __init__(self) -> None:
        self.collections: dict[str, FakeCollection] = {}

    def collection(self, name: str) -> FakeCollection:
        if name not in self.collections:
            self.collections[name] = FakeCollection(name)
        return self.collections[name]


class FakeApiError(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        super().__init__(message)


class FakeEmbeddingClient:
    def __init__(self, fail_fn: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._fail_fn = fail_fn
        self.models = SimpleNamespace(embed_content=self._embed_content)

    def _embed_content(
        self, *, model: str, contents: str, config: Any
    ) -> SimpleNamespace:
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self._fail_fn is not None:
            error = self._fail_fn(len(self.calls), contents)
            if error is not None:
                raise error
        return SimpleNamespace(
            embeddings=[SimpleNamespace(values=[0.01, 0.02, 0.03])]
        )


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, responses: dict[str, FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(url)
        response = self.responses.get(url)
        if response is None:
            raise AssertionError(f"Unexpected URL fetched: {url}")
        return response


def make_config(**overrides: Any) -> update_docs.IngestionConfig:
    defaults: dict[str, Any] = {
        "max_pages": 10,
        "max_embeddings": 750,
        "crawl_delay": 0.0,
        "embed_rpm": 0.0,
        "max_embed_retries": 3,
        "backoff_base": 0.0,
        "backoff_max": 0.0,
        "chunk_size": 1500,
        "chunk_overlap": 200,
        "min_content_chars": 80,
    }
    defaults.update(overrides)
    return update_docs.IngestionConfig(**defaults)


def make_embedder(
    client: FakeEmbeddingClient, config: update_docs.IngestionConfig, **overrides: Any
) -> update_docs.GeminiEmbedder:
    kwargs: dict[str, Any] = {
        "model": config.embedding_model,
        "dimensions": config.embedding_dimensions,
        "max_embeddings": config.max_embeddings,
        "rpm": config.embed_rpm,
        "max_retries": config.max_embed_retries,
        "backoff_base": config.backoff_base,
        "backoff_max": config.backoff_max,
    }
    kwargs.update(overrides)
    return update_docs.GeminiEmbedder(client, **kwargs)


def page_html(title: str, paragraphs: list[str]) -> str:
    body = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><main>{body}</main></body></html>"
    )


def state_for(
    db: FakeFirestore, url: str, config: update_docs.IngestionConfig
) -> dict[str, Any] | None:
    doc_id = update_docs.state_doc_id(url)
    return db.collection(config.state_collection).docs.get(doc_id)


def test_unchanged_page_skip_uses_zero_embeds() -> None:
    url = "https://cloud.google.com/run/docs/quickstarts/build-and-deploy"
    html = page_html(
        "Cloud Run quickstart",
        ["Google Cloud Run documentation content for incremental sync tests. " * 6],
    )
    config = make_config(max_pages=5)
    db = FakeFirestore()
    lastmod = "2026-01-01T00:00:00+00:00"
    entries = {url: lastmod}

    client1 = FakeEmbeddingClient()
    embedder1 = make_embedder(client1, config)
    session1 = FakeSession({url: FakeResponse(200, html)})
    stats1 = update_docs.run_sync(
        session1,
        db,
        embedder1,
        entries,
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert stats1.updated == 1
    assert stats1.new_chunks_embedded == 1
    assert len(client1.calls) == 1
    assert session1.calls == [url]
    state1 = state_for(db, url, config)
    assert state1 is not None
    assert state1["content_hash"]
    assert state1["sitemap_lastmod"] == lastmod

    # Same sitemap lastmod: skip fetching and spend 0 embeddings.
    client2 = FakeEmbeddingClient()
    embedder2 = make_embedder(client2, config)
    session2 = FakeSession({url: FakeResponse(200, html)})
    stats2 = update_docs.run_sync(
        session2,
        db,
        embedder2,
        entries,
        config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert session2.calls == []
    assert client2.calls == []
    assert stats2.unchanged_skipped == 1
    assert stats2.pages_checked == 1
    assert stats2.updated == 0

    # Changed lastmod but identical page content: fetch, then 0 embeddings.
    client3 = FakeEmbeddingClient()
    embedder3 = make_embedder(client3, config)
    session3 = FakeSession({url: FakeResponse(200, html)})
    new_lastmod = "2026-02-01T00:00:00+00:00"
    stats3 = update_docs.run_sync(
        session3,
        db,
        embedder3,
        {url: new_lastmod},
        config,
        now_fn=lambda: "2026-02-02T00:00:00+00:00",
    )
    assert session3.calls == [url]
    assert client3.calls == []
    assert stats3.unchanged_skipped == 1
    assert stats3.updated == 0
    state3 = state_for(db, url, config)
    assert state3 is not None
    assert state3["last_checked_at"] == "2026-02-02T00:00:00+00:00"
    assert state3["sitemap_lastmod"] == new_lastmod


def test_partial_chunk_diff_reuses_unchanged_and_deletes_orphans() -> None:
    url = "https://cloud.google.com/kubernetes-engine/docs/concepts/overview"
    paragraph_a = "Alpha " + "a" * 90
    paragraph_b = "Bravo " + "b" * 90
    paragraph_c = "Charlie " + "c" * 90
    config = make_config(chunk_size=120, chunk_overlap=10)
    db = FakeFirestore()
    entries = {url: None}

    client1 = FakeEmbeddingClient()
    embedder1 = make_embedder(client1, config)
    stats1 = update_docs.run_sync(
        FakeSession(
            {url: FakeResponse(200, page_html("GKE overview", [paragraph_a, paragraph_b, paragraph_c]))}
        ),
        db,
        embedder1,
        entries,
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert stats1.updated == 1
    assert stats1.new_chunks_embedded == 3
    assert len(client1.calls) == 3
    chunks_v1 = db.collection(config.collection).docs
    assert len(chunks_v1) == 3
    content_v1 = sorted(doc["content"] for doc in chunks_v1.values())
    assert content_v1 == [paragraph_a, paragraph_b, paragraph_c]
    orphan_doc_id = update_docs.chunk_doc_id(url, 2)
    assert orphan_doc_id in chunks_v1

    # Remove the middle paragraph: A stays at index 0, C moves to index 1
    # (reused), and old index 2 becomes an orphan that must be deleted.
    client2 = FakeEmbeddingClient()
    embedder2 = make_embedder(client2, config)
    stats2 = update_docs.run_sync(
        FakeSession(
            {url: FakeResponse(200, page_html("GKE overview", [paragraph_a, paragraph_c]))}
        ),
        db,
        embedder2,
        entries,
        config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert client2.calls == []
    assert stats2.updated == 1
    assert stats2.new_chunks_embedded == 0
    assert stats2.orphan_chunks_deleted == 1
    chunks_v2 = db.collection(config.collection).docs
    assert len(chunks_v2) == 2
    assert orphan_doc_id not in chunks_v2
    assert sorted(doc["content"] for doc in chunks_v2.values()) == [
        paragraph_a,
        paragraph_c,
    ]
    state = state_for(db, url, config)
    assert state is not None
    assert len(state["chunk_hashes"]) == 2
    assert len(state["chunk_doc_ids"]) == 2


def test_budget_cap_750_graceful_stop_and_resume() -> None:
    assert update_docs.DEFAULT_MAX_EMBEDDINGS_PER_RUN == 750
    assert update_docs.IngestionConfig().max_embeddings == 750

    url = "https://cloud.google.com/run/docs/reference"
    paragraphs = [f"Paragraph {index:04d} " + "x" * 85 for index in range(800)]
    html = page_html("Large reference page", paragraphs)
    config = make_config(max_embeddings=750, chunk_size=120, chunk_overlap=10)
    db = FakeFirestore()
    entries = {url: None}

    client1 = FakeEmbeddingClient()
    embedder1 = make_embedder(client1, config)
    stats1 = update_docs.run_sync(
        FakeSession({url: FakeResponse(200, html)}),
        db,
        embedder1,
        entries,
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert len(client1.calls) == 750
    assert stats1.stop_reason == "budget"
    assert stats1.budget_quota_deferred == 1
    assert stats1.new_chunks_embedded == 750
    assert stats1.pages_checked == 0
    assert stats1.updated == 0
    assert stats1.hard_failures == 0
    assert update_docs.determine_exit_code(stats1, config) == 0
    assert len(db.collection(config.collection).docs) == 750
    assert state_for(db, url, config) is None

    # Next day's fresh budget resumes the same page, reusing 750 chunks and
    # embedding only the 50 remaining chunks.
    client2 = FakeEmbeddingClient()
    embedder2 = make_embedder(client2, config)
    stats2 = update_docs.run_sync(
        FakeSession({url: FakeResponse(200, html)}),
        db,
        embedder2,
        entries,
        config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert len(client2.calls) == 50
    assert stats2.stop_reason is None
    assert stats2.pages_checked == 1
    assert stats2.updated == 1
    assert stats2.new_chunks_embedded == 50
    assert stats2.orphan_chunks_deleted == 0
    assert len(db.collection(config.collection).docs) == 800
    state = state_for(db, url, config)
    assert state is not None
    assert len(state["chunk_hashes"]) == 800
    assert len(state["chunk_doc_ids"]) == 800


def test_daily_quota_429_circuit_breaker_stops_gracefully() -> None:
    url = "https://cloud.google.com/run/docs/quotas"
    paragraph_a = "Alpha " + "a" * 90
    paragraph_b = "Bravo " + "b" * 90
    config = make_config(chunk_size=120, chunk_overlap=10)
    db = FakeFirestore()
    quota_message = (
        "429 RESOURCE_EXHAUSTED: Quota exceeded for metric: "
        "generativelanguage.googleapis.com/embed_content_free_tier_requests, "
        "limit: 1000, EmbedContentRequestsPerDayPerProjectPerModel-FreeTier, "
        "per day limit exceeded"
    )

    def always_quota(call_index: int, content: str) -> Exception:
        return FakeApiError(429, quota_message)

    client = FakeEmbeddingClient(fail_fn=always_quota)
    embedder = make_embedder(client, config)
    stats = update_docs.run_sync(
        FakeSession(
            {url: FakeResponse(200, page_html("Quotas", [paragraph_a, paragraph_b]))}
        ),
        db,
        embedder,
        {url: None},
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert len(client.calls) == 1  # daily quota is a circuit breaker: no retries
    assert embedder.used == 1
    assert embedder.successful == 0
    assert stats.stop_reason == "quota"
    assert stats.budget_quota_deferred == 1
    assert stats.new_chunks_embedded == 0
    assert stats.hard_failures == 0
    assert update_docs.determine_exit_code(stats, config) == 0
    assert db.collection(config.collection).docs == {}


def test_transient_429_retries_with_jittered_backoff() -> None:
    def fail_first(call_index: int, content: str) -> Exception | None:
        if call_index == 1:
            return FakeApiError(429, "RESOURCE_EXHAUSTED: requests per minute limit")
        return None

    client = FakeEmbeddingClient(fail_fn=fail_first)
    sleeps: list[float] = []
    embedder = update_docs.GeminiEmbedder(
        client,
        max_embeddings=10,
        rpm=0.0,
        max_retries=2,
        backoff_base=1.0,
        backoff_max=10.0,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: 0.0,
        rand_fn=lambda: 0.5,
    )
    values = embedder.embed("hello world")
    assert values == [0.01, 0.02, 0.03]
    assert len(client.calls) == 2
    assert embedder.used == 2
    assert embedder.successful == 1
    assert sleeps == [1.0]


def test_queue_priority_never_indexed_then_changed_then_oldest() -> None:
    config = make_config(max_pages=10)
    base = "https://cloud.google.com/run/docs/"
    entries = {
        f"{base}a": "2026-01-01T00:00:00+00:00",
        f"{base}b": "2026-01-01T00:00:00+00:00",
        f"{base}c": "2026-02-01T00:00:00+00:00",
        f"{base}d": None,
    }
    states = {
        f"{base}b": {
            "url": f"{base}b",
            "content_hash": "indexed",
            "sitemap_lastmod": "2026-01-01T00:00:00+00:00",
            "last_checked_at": "2020-01-01T00:00:00+00:00",
        },
        f"{base}c": {
            "url": f"{base}c",
            "content_hash": "indexed",
            "sitemap_lastmod": "2026-01-01T00:00:00+00:00",
            "last_checked_at": "2024-01-01T00:00:00+00:00",
        },
    }
    queue = update_docs.select_queue(entries, states, config)
    assert [url for url, _ in queue] == [
        f"{base}a",
        f"{base}d",
        f"{base}c",
        f"{base}b",
    ]


def test_404_after_three_consecutive_runs_removes_chunks_and_state() -> None:
    url = "https://cloud.google.com/run/docs/removed-page"
    paragraph = "Removed Google Cloud Run documentation content " * 6
    config = make_config(min_content_chars=80)
    db = FakeFirestore()
    entries = {url: None}

    client1 = FakeEmbeddingClient()
    stats1 = update_docs.run_sync(
        FakeSession({url: FakeResponse(200, page_html("Removed", [paragraph]))}),
        db,
        make_embedder(client1, config),
        entries,
        config,
    )
    assert stats1.updated == 1
    assert state_for(db, url, config) is not None

    def not_found_session() -> FakeSession:
        return FakeSession(
            {url: FakeResponse(404, "not found", headers={"Content-Type": "text/plain"})}
        )

    for expected_failures in (1, 2, 3):
        client = FakeEmbeddingClient()
        stats = update_docs.run_sync(
            not_found_session(),
            db,
            make_embedder(client, config),
            entries,
            config,
        )
        assert client.calls == []
        assert stats.hard_failures == 1
        state = state_for(db, url, config)
        if expected_failures < 3:
            assert state is not None
            assert state["consecutive_failures"] == expected_failures
            assert len(db.collection(config.collection).docs) >= 1
        else:
            assert state is None
            assert db.collection(config.collection).docs == {}
            assert stats.orphan_chunks_deleted >= 1


def test_default_config_from_env_and_summary_table() -> None:
    config = update_docs.IngestionConfig.from_env()
    assert config.max_embeddings == 750
    assert config.max_pages == 200
    assert config.not_found_delete_after == 3

    stats = update_docs.SyncStats(
        pages_checked=5,
        unchanged_skipped=2,
        updated=3,
        new_chunks_embedded=12,
        orphan_chunks_deleted=4,
        budget_quota_deferred=1,
        hard_failures=0,
    )
    table = update_docs.format_summary_table(stats)
    for label in (
        "Pages Checked",
        "Unchanged/Skipped",
        "Updated",
        "New Chunks Embedded",
        "Orphan Chunks Deleted",
        "Budget/Quota Deferred",
        "Hard Failures",
    ):
        assert label in table
    assert "| Pages Checked | 5 |" in table


def test_sitemap_parser_extracts_entries_and_lastmod() -> None:
    body = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        b"<url><loc>https://cloud.google.com/run/docs/a</loc>"
        b"<lastmod>2026-01-01T00:00:00+00:00</lastmod></url>"
        b"<url><loc>https://cloud.google.com/run/docs/b</loc></url>"
        b"</urlset>"
    )
    children, pages = update_docs.parse_sitemap_document(body)
    assert children == []
    assert pages == [
        ("https://cloud.google.com/run/docs/a", "2026-01-01T00:00:00+00:00"),
        ("https://cloud.google.com/run/docs/b", None),
    ]
    assert update_docs.state_doc_id("https://cloud.google.com/run/docs/a") == (
        hashlib.sha256(b"https://cloud.google.com/run/docs/a").hexdigest()
    )
