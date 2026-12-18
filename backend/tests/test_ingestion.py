"""Unit tests for the quota-budgeted, incremental ingestion pipeline.

All Firestore and Cloudflare Workers AI interactions are mocked; no network or
GCP access is required.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ingestion import cf_embedding, update_docs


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


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        headers: dict[str, str] | None = None,
        json_data: Any = None,
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")
        self._json_data = json_data
        self._json_error = json_error
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        if self._json_data is None:
            raise ValueError("no JSON body")
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        post_responses: list[Any] | None = None,
        *,
        auto_embed: bool = True,
    ) -> None:
        self.responses = dict(responses or {})
        self.post_responses = list(post_responses or [])
        self.auto_embed = auto_embed
        self.calls: list[str] = []
        self.request_headers: list[dict[str, str]] = []
        self.post_calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(url)
        self.request_headers.append(dict(kwargs.get("headers") or {}))
        response = self.responses.get(url)
        if response is None:
            raise AssertionError(f"Unexpected URL fetched: {url}")
        if callable(response):
            response = response(self.request_headers[-1])
        return response

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.post_calls.append({"url": url, **kwargs})
        if self.post_responses:
            response = self.post_responses.pop(0)
            if callable(response):
                response = response(kwargs)
            return response
        if not self.auto_embed:
            raise AssertionError(f"Unexpected POST: {url}")
        payload = kwargs.get("json") or {}
        inputs = payload.get("input") or []
        data = [
            {"object": "embedding", "index": index, "embedding": [0.01, 0.02, 0.03]}
            for index, _ in enumerate(inputs)
        ]
        return FakeResponse(200, json_data={"data": data, "success": True})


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
        "embedding_dimensions": 3,
    }
    defaults.update(overrides)
    return update_docs.IngestionConfig(**defaults)


def make_embedder(
    session: FakeSession, config: update_docs.IngestionConfig, **overrides: Any
) -> update_docs.CloudflareEmbedder:
    kwargs: dict[str, Any] = {
        "account_id": "test-account",
        "api_token": "test-token",
        "model": config.embedding_model,
        "dimensions": config.embedding_dimensions,
        "max_embeddings": config.max_embeddings,
        "rpm": config.embed_rpm,
        "max_retries": config.max_embed_retries,
        "backoff_base": config.backoff_base,
        "backoff_max": config.backoff_max,
    }
    kwargs.update(overrides)
    return update_docs.CloudflareEmbedder(session, **kwargs)


def embedding_ok(values: list[float] | None = None) -> FakeResponse:
    return FakeResponse(
        200,
        json_data={
            "result": {
                "data": [{"embedding": values or [0.01, 0.02, 0.03]}],
                "success": True,
            }
        },
    )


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

    session1 = FakeSession({url: FakeResponse(200, html)})
    embedder1 = make_embedder(session1, config)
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
    assert len(session1.post_calls) == 1
    assert session1.post_calls[0]["url"] == (
        "https://api.cloudflare.com/client/v4/accounts/test-account/"
        "ai/run/@cf/google/embeddinggemma-2"
    )
    assert session1.post_calls[0]["headers"]["Authorization"] == "Bearer test-token"
    document_input = session1.post_calls[0]["json"]["input"][0]
    assert document_input.startswith("title: Cloud Run quickstart | text: ")
    assert session1.calls == [url]
    state1 = state_for(db, url, config)
    assert state1 is not None
    assert state1["content_hash"]
    assert state1["sitemap_lastmod"] == lastmod
    assert state1["embedding_model"] == "@cf/google/embeddinggemma-2"

    # Same sitemap lastmod: skip fetching and spend 0 embeddings.
    session2 = FakeSession({url: FakeResponse(200, html)})
    embedder2 = make_embedder(session2, config)
    stats2 = update_docs.run_sync(
        session2,
        db,
        embedder2,
        entries,
        config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert session2.calls == []
    assert session2.post_calls == []
    assert stats2.unchanged_skipped == 1
    assert stats2.pages_checked == 1
    assert stats2.updated == 0

    # Changed lastmod but identical page content: fetch, then 0 embeddings.
    session3 = FakeSession({url: FakeResponse(200, html)})
    embedder3 = make_embedder(session3, config)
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
    assert session3.post_calls == []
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

    session1 = FakeSession(
        {
            url: FakeResponse(
                200, page_html("GKE overview", [paragraph_a, paragraph_b, paragraph_c])
            )
        }
    )
    stats1 = update_docs.run_sync(
        session1,
        db,
        make_embedder(session1, config),
        entries,
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert stats1.updated == 1
    assert stats1.new_chunks_embedded == 3
    assert len(session1.post_calls) == 3
    chunks_v1 = db.collection(config.collection).docs
    assert len(chunks_v1) == 3
    content_v1 = sorted(doc["content"] for doc in chunks_v1.values())
    assert content_v1 == [paragraph_a, paragraph_b, paragraph_c]
    orphan_doc_id = update_docs.chunk_doc_id(url, 2)
    assert orphan_doc_id in chunks_v1

    # Remove the middle paragraph: A stays at index 0, C moves to index 1
    # (reused), and old index 2 becomes an orphan that must be deleted.
    session2 = FakeSession(
        {
            url: FakeResponse(
                200, page_html("GKE overview", [paragraph_a, paragraph_c])
            )
        }
    )
    stats2 = update_docs.run_sync(
        session2,
        db,
        make_embedder(session2, config),
        entries,
        config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert session2.post_calls == []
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

    session1 = FakeSession({url: FakeResponse(200, html)})
    stats1 = update_docs.run_sync(
        session1,
        db,
        make_embedder(session1, config),
        entries,
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert len(session1.post_calls) == 750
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
    session2 = FakeSession({url: FakeResponse(200, html)})
    stats2 = update_docs.run_sync(
        session2,
        db,
        make_embedder(session2, config),
        entries,
        config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert len(session2.post_calls) == 50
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
    quota_response = FakeResponse(
        429,
        json_data={
            "success": False,
            "errors": [
                {
                    "code": 4006,
                    "message": (
                        "Free allocation of 10,000 Neurons per day has been used up."
                    ),
                }
            ],
        },
    )
    session = FakeSession(
        {url: FakeResponse(200, page_html("Quotas", [paragraph_a, paragraph_b]))},
        post_responses=[quota_response],
        auto_embed=False,
    )
    stats = update_docs.run_sync(
        session,
        db,
        make_embedder(session, config),
        {url: None},
        config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    assert len(session.post_calls) == 1  # daily quota is a circuit breaker: no retries
    assert stats.stop_reason == "quota"
    assert stats.budget_quota_deferred == 1
    assert stats.new_chunks_embedded == 0
    assert stats.hard_failures == 0
    assert update_docs.determine_exit_code(stats, config) == 0
    assert db.collection(config.collection).docs == {}


def test_transient_429_retries_with_jittered_backoff() -> None:
    rate_limited = FakeResponse(
        429,
        json_data={
            "success": False,
            "errors": [{"message": "Rate limit exceeded, retry later"}],
        },
    )
    session = FakeSession(
        post_responses=[rate_limited, embedding_ok([0.1, 0.2, 0.3])],
        auto_embed=False,
    )
    sleeps: list[float] = []
    embedder = update_docs.CloudflareEmbedder(
        session,
        account_id="account",
        api_token="token",
        dimensions=3,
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
    assert values == [0.1, 0.2, 0.3]
    assert len(session.post_calls) == 2
    assert embedder.used == 2
    assert embedder.successful == 1
    assert sleeps == [1.0]


def test_cloudflare_embedding_response_shapes() -> None:
    assert cf_embedding.parse_embeddings(
        {"result": {"data": [{"embedding": [1, 2, 3]}]}},
        expected_count=1,
        expected_dimensions=3,
    ) == [[1.0, 2.0, 3.0]]
    assert cf_embedding.parse_embeddings(
        {"data": [{"embedding": [4, 5, 6]}]},
        expected_count=1,
        expected_dimensions=3,
    ) == [[4.0, 5.0, 6.0]]
    try:
        cf_embedding.parse_embeddings(
            {"result": {"data": [{"embedding": [1, 2]}]}},
            expected_count=1,
            expected_dimensions=3,
        )
    except cf_embedding.CloudflareEmbeddingError as error:
        assert "dimension mismatch" in str(error).lower()
    else:
        raise AssertionError("expected dimension mismatch error")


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

    session1 = FakeSession({url: FakeResponse(200, page_html("Removed", [paragraph]))})
    stats1 = update_docs.run_sync(
        session1,
        db,
        make_embedder(session1, config),
        entries,
        config,
    )
    assert stats1.updated == 1
    assert state_for(db, url, config) is not None

    for expected_failures in (1, 2, 3):
        session = FakeSession(
            {url: FakeResponse(404, "not found", headers={"Content-Type": "text/plain"})}
        )
        stats = update_docs.run_sync(
            session,
            db,
            make_embedder(session, config),
            entries,
            config,
        )
        assert session.post_calls == []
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


def test_default_config_from_env_and_summary_table(capsys: Any) -> None:
    config = update_docs.IngestionConfig.from_env()
    assert config.max_embeddings == 750
    assert config.max_pages == 200
    assert config.max_corpus_urls == 500
    assert config.stale_after_days == 14
    assert config.not_found_delete_after == 3
    assert config.embedding_model == "@cf/google/embeddinggemma-2"

    stats = update_docs.SyncStats(
        pages_checked=5,
        unchanged_skipped=2,
        updated=3,
        new_chunks_embedded=12,
        orphan_chunks_deleted=4,
        budget_quota_deferred=1,
        hard_failures=0,
        corpus_urls=40,
        indexed_pages=25,
        never_indexed_pages=15,
        stale_pages=2,
        failing_pages=1,
        sitemap_cached=3,
        sitemap_fetched=1,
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
        "Curated Corpus URLs",
        "Indexed Pages",
        "Never Indexed",
        "Stale Indexed Pages",
        "Failing Pages",
        "Sitemap Cache Hits",
        "Sitemap Child Fetches",
    ):
        assert label in table
    assert "| Pages Checked | 5 |" in table
    assert "**Warnings:**" in table

    update_docs.emit_health_annotations(stats)
    output = capsys.readouterr().out
    assert "::warning title=Docs sync staleness::" in output
    assert "::warning title=Docs sync failing pages::" in output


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


def test_embedding_model_change_reembeds_even_when_content_unchanged() -> None:
    url = "https://cloud.google.com/run/docs/model-change"
    html = page_html(
        "Model change page",
        ["Cloud Run embedding model migration documentation content. " * 6],
    )
    lastmod = "2026-01-01T00:00:00+00:00"
    db = FakeFirestore()
    old_config = make_config(embedding_model="gemini-embedding-001")
    session1 = FakeSession({url: FakeResponse(200, html)})
    update_docs.run_sync(
        session1,
        db,
        make_embedder(session1, old_config),
        {url: lastmod},
        old_config,
        now_fn=lambda: "2026-01-02T00:00:00+00:00",
    )
    old_state = state_for(db, url, old_config)
    assert old_state is not None
    assert old_state["embedding_model"] == "gemini-embedding-001"

    new_config = make_config()
    session2 = FakeSession({url: FakeResponse(200, html)})
    stats = update_docs.run_sync(
        session2,
        db,
        make_embedder(session2, new_config),
        {url: lastmod},
        new_config,
        now_fn=lambda: "2026-01-03T00:00:00+00:00",
    )
    assert session2.calls == [url]
    assert len(session2.post_calls) == 1
    assert stats.updated == 1
    new_state = state_for(db, url, new_config)
    assert new_state is not None
    assert new_state["embedding_model"] == "@cf/google/embeddinggemma-2"
    chunks = db.collection(new_config.collection).docs
    assert all(
        doc["embedding_model"] == "@cf/google/embeddinggemma-2"
        for doc in chunks.values()
    )


def test_sitemap_cache_hits_conditional_304_and_filtered_entries() -> None:
    index_url = "https://cloud.google.com/sitemap.xml"
    child_url = "https://cloud.google.com/sitemap-gke.xml"
    in_scope = "https://cloud.google.com/kubernetes-engine/docs/concepts/overview"
    out_of_scope = "https://cloud.google.com/vertex-ai/docs/overview"
    index_body = (
        '<sitemapindex><sitemap><loc>' + child_url + "</loc>"
        "<lastmod>2026-01-01T00:00:00+00:00</lastmod></sitemap></sitemapindex>"
    )
    child_body = (
        "<urlset>"
        f"<url><loc>{in_scope}</loc>"
        "<lastmod>2025-12-01T00:00:00+00:00</lastmod></url>"
        f"<url><loc>{out_of_scope}</loc></url>"
        "</urlset>"
    )
    config = make_config(sitemap_workers=1)

    # First run downloads the child sitemap and caches in-scope entries.
    db = FakeFirestore()
    stats1 = update_docs.SyncStats()
    session1 = FakeSession(
        {
            index_url: FakeResponse(200, index_body),
            child_url: FakeResponse(
                200,
                child_body,
                headers={"ETag": '"v1"', "Last-Modified": "Mon, 01 Dec 2025 00:00:00 GMT"},
            ),
        }
    )
    entries1 = update_docs.collect_sitemap_entries(
        session1, config, db=db, stats=stats1
    )
    assert entries1 == {in_scope: "2025-12-01T00:00:00+00:00"}
    assert stats1.sitemap_fetched == 1
    assert stats1.sitemap_cached == 0
    cache_docs = db.collection(config.sitemap_cache_collection).docs
    assert len(cache_docs) == 1
    cached = cache_docs[update_docs.sitemap_cache_doc_id(child_url)]
    assert cached["lastmod"] == "2026-01-01T00:00:00+00:00"
    assert cached["scope_signature"] == update_docs.sitemap_scope_signature()
    assert cached["entries"] == [
        {"loc": in_scope, "lastmod": "2025-12-01T00:00:00+00:00"}
    ]

    # Second run with the same index lastmod reuses cache without child fetch.
    stats2 = update_docs.SyncStats()
    session2 = FakeSession({index_url: FakeResponse(200, index_body)})
    entries2 = update_docs.collect_sitemap_entries(
        session2, config, db=db, stats=stats2
    )
    assert entries2 == entries1
    assert session2.calls == [index_url]
    assert stats2.sitemap_cached == 1
    assert stats2.sitemap_fetched == 0

    # Changed index lastmod triggers a conditional request; 304 reuses cache.
    changed_index = index_body.replace("2026-01-01", "2026-02-01")
    stats3 = update_docs.SyncStats()
    session3 = FakeSession(
        {
            index_url: FakeResponse(200, changed_index),
            child_url: FakeResponse(304, ""),
        }
    )
    entries3 = update_docs.collect_sitemap_entries(
        session3, config, db=db, stats=stats3
    )
    assert entries3 == entries1
    assert stats3.sitemap_cached == 1
    assert stats3.sitemap_fetched == 0
    conditional_headers = session3.request_headers[-1]
    assert conditional_headers["If-None-Match"] == '"v1"'
    assert (
        conditional_headers["If-Modified-Since"]
        == "Mon, 01 Dec 2025 00:00:00 GMT"
    )
    updated_cache = db.collection(config.sitemap_cache_collection).docs[
        update_docs.sitemap_cache_doc_id(child_url)
    ]
    assert updated_cache["lastmod"] == "2026-02-01T00:00:00+00:00"


def test_curate_entries_caps_corpus_preserving_indexed_and_core_products() -> None:
    indexed_run = "https://cloud.google.com/run/docs/indexed-run"
    indexed_docs = "https://cloud.google.com/docs/indexed-docs"
    states = {
        indexed_run: {"url": indexed_run, "content_hash": "h"},
        indexed_docs: {"url": indexed_docs, "content_hash": "h"},
    }
    entries = {
        indexed_docs: None,
        indexed_run: None,
        "https://cloud.google.com/kubernetes-engine/docs/a": None,
        "https://cloud.google.com/kubernetes-engine/docs/deep/a": None,
        "https://cloud.google.com/run/docs/r1": None,
        "https://cloud.google.com/cloud-run/docs/x": None,
        "https://cloud.google.com/compute/docs/c1": None,
        "https://cloud.google.com/docs/d1": None,
        "https://cloud.google.com/other/ignored": None,
    }
    config = make_config(max_corpus_urls=6)
    curated = update_docs.curate_entries(entries, states, config)
    assert len(curated) == 6
    selected = set(curated)
    assert indexed_run in selected
    assert indexed_docs in selected
    assert "https://cloud.google.com/kubernetes-engine/docs/a" in selected
    assert "https://cloud.google.com/kubernetes-engine/docs/deep/a" not in selected
    assert "https://cloud.google.com/run/docs/r1" in selected
    assert "https://cloud.google.com/cloud-run/docs/x" in selected
    assert "https://cloud.google.com/compute/docs/c1" in selected
    assert "https://cloud.google.com/docs/d1" not in selected

    assert update_docs.curate_entries(entries, states, make_config(max_corpus_urls=0)) == {}
    assert update_docs.curate_entries(
        entries, states, make_config(max_corpus_urls=99)
    ) == entries


def test_health_counts_and_sync_status_persistence() -> None:
    new_url = "https://cloud.google.com/run/docs/new-page"
    stale_url = "https://cloud.google.com/run/docs/stale-page"
    failing_url = "https://cloud.google.com/run/docs/failing-page"
    paragraph = "Cloud Run health snapshot documentation content " * 6
    config = make_config(stale_after_days=14)
    db = FakeFirestore()

    def seed_state(url: str, **fields: Any) -> None:
        doc_id = update_docs.state_doc_id(url)
        db.collection(config.state_collection).docs[doc_id] = {
            "url": url,
            "content_hash": "existing",
            "last_checked_at": "2026-02-25T00:00:00+00:00",
            "sitemap_lastmod": "2026-02-01T00:00:00+00:00",
            "consecutive_failures": 0,
            **fields,
        }

    seed_state(stale_url, last_checked_at="2025-12-01T00:00:00+00:00")
    seed_state(failing_url, consecutive_failures=2)
    entries = {new_url: "2026-02-20T00:00:00+00:00"}

    health = update_docs.compute_corpus_health(
        entries,
        update_docs.load_sync_states(db, config),
        now=update_docs._parse_iso_timestamp("2026-03-01T00:00:00+00:00"),
        stale_after_days=config.stale_after_days,
    )
    assert health == {
        "indexed_pages": 2,
        "never_indexed_pages": 1,
        "stale_pages": 1,
        "failing_pages": 1,
    }

    # A run with zero embedding budget defers the never-indexed page and
    # persists the health snapshot to rag_sync_status/current.
    session = FakeSession({new_url: FakeResponse(200, page_html("New", [paragraph]))})
    stats = update_docs.run_sync(
        session,
        db,
        make_embedder(session, config, max_embeddings=0),
        entries,
        config,
        now_fn=lambda: "2026-03-01T01:00:00+00:00",
    )
    assert stats.stop_reason == "budget"
    assert stats.corpus_urls == 1
    assert stats.indexed_pages == 2
    assert stats.never_indexed_pages == 1
    assert stats.stale_pages == 1
    assert stats.failing_pages == 1
    status = db.collection(config.status_collection).docs.get("current")
    assert status is not None
    assert status["updated_at"] == "2026-03-01T01:00:00+00:00"
    assert status["corpus_urls"] == 1
    assert status["corpus_limit"] == config.max_corpus_urls
    assert status["indexed_pages"] == 2
    assert status["never_indexed_pages"] == 1
    assert status["stale_pages"] == 1
    assert status["failing_pages"] == 1
    assert status["stop_reason"] == "budget"
    assert status["embedding_budget"] == 0
