"""Quota-budgeted, incremental, resumable ingestion for the GCP docs RAG.

Pipeline (free-tier friendly):
    1. Discover Google Cloud documentation URLs + ``lastmod`` from the sitemap.
    2. Skip fetching pages whose ``lastmod`` matches the indexed sync state
       (unless ``FORCE_REINDEX=true``).
    3. Crawl changed/new pages (rate-limit friendly, full TLS verification).
    4. Extract clean Markdown and hash the page content. Unchanged pages spend
       0 embedding calls.
    5. Chunk the Markdown and diff chunk SHA-256 hashes: only new/modified
       chunks call Gemini embeddings; unchanged chunks are reused, and
       orphaned Firestore chunk documents are deleted.
    6. Embed with ``gemini-embedding-001`` (768 dimensions) under a per-run
       budget (default 750/day) so live user queries keep quota headroom.
    7. Upsert Firestore chunks + per-URL sync state in ``rag_sync_state``.

Firestore chunk schema (must stay in sync with ``agent/rag_tool.py``):
    Collection: gcloud_docs
    Fields: content, url, title, embedding (vector), embedding_model,
            chunk_index, content_sha256, updated_at

Firestore sync-state schema:
    Collection: rag_sync_state (document id = sha256(url))
    Fields: url, sitemap_lastmod, content_hash, chunk_hashes, chunk_doc_ids,
            last_checked_at, last_indexed_at, consecutive_failures

Credentials are read from environment variables only:
    FIREBASE_CREDENTIALS_JSON  - service account JSON (string), or
    FIREBASE_CREDENTIALS_PATH  - path to the service account file
    GEMINI_API_KEY             - key used for embedding generation
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import random
import re
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse
from xml.etree import ElementTree as ET

import firebase_admin
import requests
from bs4 import BeautifulSoup
from firebase_admin import credentials, firestore
from google import genai
from google.cloud.firestore_v1.vector import Vector
from google.genai import types as genai_types
from markdownify import markdownify as md

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("ingestion")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SITEMAP_INDEX = "https://cloud.google.com/sitemap.xml"
ALLOWED_HOSTS = ("cloud.google.com", "docs.cloud.google.com")

# Focus on the GCP + Kubernetes documentation areas that the RAG agent serves.
CRAWL_PREFIXES = (
    "/kubernetes-engine",
    "/run",
    "/cloud-run",
    "/compute",
    "/gke",
    "/cloud-functions",
    "/appengine",
    "/batch",
    "/storage",
    "/cloud-sql",
    "/alloydb",
    "/iam",
    "/secret-manager",
    "/kms",
    "/artifact-registry",
    "/cloud-build",
    "/deploy",
    "/config-connector",
    "/anthos",
    "/architecture",
    "/docs",
)

SKIP_PATTERNS = re.compile(
    r"(/signin|/login|/console|/terms|/policies|/privacy|/careers|/press|"
    r"/blog|/events|/reference/|/reference$|/apis/|"
    r"\.(zip|pdf|png|jpg|jpeg|svg|gif|ico|css|js)$)",
    re.IGNORECASE,
)
LANG_CODES = re.compile(
    r"/(tr|de|es|fr|it|ja|ko|pt|ru|zh|nl|pl|id|vi|th|ar)/", re.IGNORECASE
)
LOC_REGEX = re.compile(r"<loc>(https?://[^<]+)</loc>", re.IGNORECASE)
TAG_REGEX_CACHE: dict[str, re.Pattern[str]] = {}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

DEFAULT_MAX_PAGES = 200
DEFAULT_MAX_EMBEDDINGS_PER_RUN = 750
DEFAULT_CRAWL_DELAY = 0.5
DEFAULT_SITEMAP_WORKERS = 8
DEFAULT_EMBED_RPM = 60.0
DEFAULT_MAX_EMBED_RETRIES = 4
DEFAULT_BACKOFF_BASE = 2.0
DEFAULT_BACKOFF_MAX = 30.0
DEFAULT_HARD_FAILURE_THRESHOLD = 10
DEFAULT_NOT_FOUND_DELETE_AFTER = 3
DEFAULT_CHUNK_SIZE = 1500
DEFAULT_CHUNK_OVERLAP = 200
DEFAULT_MIN_CONTENT_CHARS = 200

DEFAULT_COLLECTION = "gcloud_docs"
DEFAULT_STATE_COLLECTION = "rag_sync_state"
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_EMBEDDING_DIMENSIONS = 768


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class IngestionConfig:
    max_pages: int = DEFAULT_MAX_PAGES
    max_embeddings: int = DEFAULT_MAX_EMBEDDINGS_PER_RUN
    crawl_delay: float = DEFAULT_CRAWL_DELAY
    sitemap_workers: int = DEFAULT_SITEMAP_WORKERS
    embed_rpm: float = DEFAULT_EMBED_RPM
    max_embed_retries: int = DEFAULT_MAX_EMBED_RETRIES
    backoff_base: float = DEFAULT_BACKOFF_BASE
    backoff_max: float = DEFAULT_BACKOFF_MAX
    force: bool = False
    hard_failure_threshold: int = DEFAULT_HARD_FAILURE_THRESHOLD
    not_found_delete_after: int = DEFAULT_NOT_FOUND_DELETE_AFTER
    chunk_size: int = DEFAULT_CHUNK_SIZE
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP
    min_content_chars: int = DEFAULT_MIN_CONTENT_CHARS
    collection: str = DEFAULT_COLLECTION
    state_collection: str = DEFAULT_STATE_COLLECTION
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    embedding_dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS
    sitemap_index: str = SITEMAP_INDEX

    @classmethod
    def from_env(cls) -> IngestionConfig:
        return cls(
            max_pages=max(0, _env_int("MAX_PAGES", DEFAULT_MAX_PAGES)),
            max_embeddings=max(
                0, _env_int("MAX_EMBEDDINGS_PER_RUN", DEFAULT_MAX_EMBEDDINGS_PER_RUN)
            ),
            crawl_delay=max(0.0, _env_float("CRAWL_DELAY", DEFAULT_CRAWL_DELAY)),
            sitemap_workers=max(
                1, _env_int("SITEMAP_WORKERS", DEFAULT_SITEMAP_WORKERS)
            ),
            embed_rpm=max(0.0, _env_float("EMBED_RPM", DEFAULT_EMBED_RPM)),
            max_embed_retries=max(
                0, _env_int("MAX_EMBED_RETRIES", DEFAULT_MAX_EMBED_RETRIES)
            ),
            backoff_base=max(
                0.0, _env_float("EMBED_BACKOFF_BASE_SECONDS", DEFAULT_BACKOFF_BASE)
            ),
            backoff_max=max(
                0.0, _env_float("EMBED_BACKOFF_MAX_SECONDS", DEFAULT_BACKOFF_MAX)
            ),
            force=_env_bool("FORCE_REINDEX", False),
            hard_failure_threshold=max(
                0,
                _env_int("HARD_FAILURE_THRESHOLD", DEFAULT_HARD_FAILURE_THRESHOLD),
            ),
            not_found_delete_after=max(
                1,
                _env_int("NOT_FOUND_DELETE_AFTER", DEFAULT_NOT_FOUND_DELETE_AFTER),
            ),
            min_content_chars=max(
                0, _env_int("MIN_CONTENT_CHARS", DEFAULT_MIN_CONTENT_CHARS)
            ),
            collection=os.getenv("FIRESTORE_COLLECTION", "").strip()
            or DEFAULT_COLLECTION,
            state_collection=os.getenv("SYNC_STATE_COLLECTION", "").strip()
            or DEFAULT_STATE_COLLECTION,
            embedding_model=os.getenv("EMBEDDING_MODEL", "").strip()
            or DEFAULT_EMBEDDING_MODEL,
            embedding_dimensions=max(
                1,
                _env_int("EMBEDDING_DIMENSIONS", DEFAULT_EMBEDDING_DIMENSIONS),
            ),
            sitemap_index=os.getenv("SITEMAP_INDEX", "").strip() or SITEMAP_INDEX,
        )


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class EmbeddingBudgetReached(Exception):
    """The per-run embedding request budget has been reached."""


class DailyQuotaExceeded(Exception):
    """The Gemini free-tier daily embedding quota has been exhausted."""


class EmbeddingTransientError(Exception):
    """Transient embedding error persisted after all retries."""


class EmbeddingFailed(Exception):
    """Non-transient embedding error."""


class PageNotFoundError(Exception):
    """The crawled documentation URL returned HTTP 404/410."""

    def __init__(self, url: str, status: int) -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.url = url
        self.status = status


# ---------------------------------------------------------------------------
# Stats / summary
# ---------------------------------------------------------------------------


@dataclass
class SyncStats:
    pages_checked: int = 0
    unchanged_skipped: int = 0
    updated: int = 0
    new_chunks_embedded: int = 0
    orphan_chunks_deleted: int = 0
    budget_quota_deferred: int = 0
    hard_failures: int = 0
    pages_queued: int = 0
    pending_total: int = 0
    embeddings_used: int = 0
    embedding_budget: int = DEFAULT_MAX_EMBEDDINGS_PER_RUN
    stop_reason: str | None = None


def format_summary_table(stats: SyncStats) -> str:
    """Render the GitHub Step Summary Markdown table."""
    lines = [
        "## GCP Documentation RAG Sync",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Pages Checked | {stats.pages_checked} |",
        f"| Unchanged/Skipped | {stats.unchanged_skipped} |",
        f"| Updated | {stats.updated} |",
        f"| New Chunks Embedded | {stats.new_chunks_embedded} |",
        f"| Orphan Chunks Deleted | {stats.orphan_chunks_deleted} |",
        f"| Budget/Quota Deferred | {stats.budget_quota_deferred} |",
        f"| Hard Failures | {stats.hard_failures} |",
        "",
        f"- Stop reason: `{stats.stop_reason or 'completed'}`",
        f"- Pages queued this run: {stats.pages_queued} / in-scope URLs: {stats.pending_total}",
        f"- Embedding requests used: {stats.embeddings_used} / budget {stats.embedding_budget}",
    ]
    return "\n".join(lines) + "\n"


def write_summary(stats: SyncStats) -> None:
    summary = format_summary_table(stats)
    log.info("Sync summary:\n%s", summary)
    path = os.getenv("SYNC_SUMMARY_PATH", "").strip()
    if path:
        try:
            Path(path).write_text(summary, encoding="utf-8")
        except OSError as error:
            log.warning("Could not write sync summary to %s: %s", path, error)


# ---------------------------------------------------------------------------
# Sitemap discovery
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _tag_text(block: str, tag: str) -> str | None:
    pattern = TAG_REGEX_CACHE.get(tag)
    if pattern is None:
        pattern = re.compile(
            rf"<{re.escape(tag)}\b[^>]*>(.*?)</{re.escape(tag)}>",
            re.IGNORECASE | re.DOTALL,
        )
        TAG_REGEX_CACHE[tag] = pattern
    match = pattern.search(block)
    if not match:
        return None
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", match.group(1), flags=re.DOTALL)
    text = text.strip()
    return text or None


def parse_sitemap_document(
    body: bytes,
) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
    """Parse a sitemap document into child sitemaps and page entries.

    Returns ``(child_sitemaps, page_entries)`` where each item is
    ``(loc, lastmod)``. Supports both ``<sitemapindex>`` and ``<urlset>``
    documents with an XML-regex fallback for malformed payloads.
    """
    children: list[tuple[str, str | None]] = []
    pages: list[tuple[str, str | None]] = []
    try:
        root_tag: str | None = None
        for event, elem in ET.iterparse(io.BytesIO(body), events=("start", "end")):
            name = _local_name(elem.tag)
            if event == "start":
                if root_tag is None:
                    root_tag = name
                continue
            if root_tag == "sitemapindex" and name == "sitemap":
                loc: str | None = None
                lastmod: str | None = None
                for child in elem:
                    child_name = _local_name(child.tag)
                    if child_name == "loc" and child.text:
                        loc = child.text.strip()
                    elif child_name == "lastmod" and child.text:
                        lastmod = child.text.strip()
                if loc:
                    children.append((loc, lastmod))
                elem.clear()
            elif root_tag != "sitemapindex" and name == "url":
                loc = None
                lastmod = None
                for child in elem:
                    child_name = _local_name(child.tag)
                    if child_name == "loc" and child.text:
                        loc = child.text.strip()
                    elif child_name == "lastmod" and child.text:
                        lastmod = child.text.strip()
                if loc:
                    pages.append((loc, lastmod))
                elem.clear()
        if children or pages:
            return children, pages
    except ET.ParseError:
        pass

    text = body.decode("utf-8", errors="ignore")
    for block in re.findall(
        r"<sitemap\b.*?</sitemap>", text, flags=re.IGNORECASE | re.DOTALL
    ):
        loc = _tag_text(block, "loc")
        if loc:
            children.append((loc, _tag_text(block, "lastmod")))
    for block in re.findall(r"<url\b.*?</url>", text, flags=re.IGNORECASE | re.DOTALL):
        loc = _tag_text(block, "loc")
        if loc:
            pages.append((loc, _tag_text(block, "lastmod")))
    if not children and not pages:
        for loc in LOC_REGEX.findall(text):
            pages.append((loc, None))
    return children, pages


def clean_url(url: str) -> str | None:
    if not url:
        return None
    lower = url.lower()
    if "hl=" in lower or LANG_CODES.search(lower):
        return None
    parsed = urlparse(url)
    if parsed.netloc not in ALLOWED_HOSTS:
        return None
    if not parsed.path.startswith(CRAWL_PREFIXES):
        return None
    if SKIP_PATTERNS.search(url):
        return None
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def collect_sitemap_entries(
    session: requests.Session, config: IngestionConfig
) -> dict[str, str | None]:
    """Return in-scope URLs mapped to their latest sitemap ``lastmod``."""
    log.info("Fetching sitemap index: %s", config.sitemap_index)
    response = session.get(config.sitemap_index, timeout=30)
    response.raise_for_status()
    children, pages = parse_sitemap_document(response.content)
    log.info(
        "Sitemap index: %d child sitemap(s), %d direct page(s)",
        len(children),
        len(pages),
    )

    entries: dict[str, str | None] = {}

    def add_entry(raw_url: str, lastmod: str | None) -> None:
        cleaned = clean_url(raw_url)
        if not cleaned:
            return
        previous = entries.get(cleaned)
        if cleaned not in entries or (
            lastmod is not None and (previous is None or lastmod > previous)
        ):
            entries[cleaned] = lastmod

    for loc, lastmod in pages:
        add_entry(loc, lastmod)

    queue = list(children)
    processed = 0
    workers = max(1, config.sitemap_workers)

    def fetch_child(
        child_url: str,
    ) -> tuple[str, bool, bytes | None, int | None, str | None]:
        try:
            response = session.get(child_url, timeout=30)
            if response.status_code != 200:
                return child_url, False, None, response.status_code, None
            return child_url, True, response.content, response.status_code, None
        except Exception as error:  # noqa: BLE001 - one bad sitemap must not stop the run
            return child_url, False, None, None, str(error)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        while queue:
            batch = [queue.pop(0)[0] for _ in range(min(workers, len(queue)))]
            results = list(executor.map(fetch_child, batch))
            for child, ok, content, status, error in results:
                processed += 1
                if not ok:
                    if error:
                        log.warning("Sitemap failed (%s): %s", child, error)
                    else:
                        log.warning("Sitemap skipped (%s): %s", status, child)
                    continue
                nested_children, child_pages = parse_sitemap_document(content or b"")
                for nested, nested_lastmod in nested_children:
                    queue.append((nested, nested_lastmod))
                for loc, lastmod in child_pages:
                    add_entry(loc, lastmod)
            if processed % 20 == 0 or not queue:
                log.info(
                    "Sitemap progress: %d child sitemap(s), %d URL(s) collected",
                    processed,
                    len(entries),
                )
            if queue and config.crawl_delay > 0:
                time.sleep(config.crawl_delay)
    return entries


# ---------------------------------------------------------------------------
# HTML -> Markdown
# ---------------------------------------------------------------------------


def fetch_markdown(
    session: requests.Session, url: str, *, min_content_chars: int = DEFAULT_MIN_CONTENT_CHARS
) -> tuple[str, str] | None:
    """Fetch a page and return ``(title, markdown)``, or None if not usable."""
    response = session.get(url, timeout=25, allow_redirects=True)
    if response.status_code in (404, 410):
        raise PageNotFoundError(url, response.status_code)
    if response.status_code != 200:
        raise requests.HTTPError(
            f"HTTP {response.status_code} for {url}", response=response
        )
    if "html" not in response.headers.get("Content-Type", "").lower():
        return None

    html = response.text
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    else:
        h1 = soup.find("h1")
        title = h1.get_text(strip=True) if h1 else "Untitled"

    for tag in soup(
        ["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "iframe"]
    ):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body
    markdown = md(str(main or soup), heading_style="ATX", bullets="-", strip=["img"])

    if len(markdown.strip()) < min_content_chars:
        log.info("Skipped (too short): %s", url)
        return None
    return title, markdown


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def chunk_markdown(
    text: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[str]:
    """Split Markdown into overlapping, paragraph-aligned chunks."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(current) + len(paragraph) + 2 <= chunk_size:
            current = f"{current}\n\n{paragraph}".strip()
            continue
        if current:
            chunks.append(current)
        if len(paragraph) > chunk_size:
            step = max(1, chunk_size - chunk_overlap)
            for start in range(0, len(paragraph), step):
                chunks.append(paragraph[start : start + chunk_size].strip())
            current = ""
        else:
            current = paragraph
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if len(chunk) >= 80]


# ---------------------------------------------------------------------------
# Embeddings (free-tier quota aware)
# ---------------------------------------------------------------------------


def _error_code(error: Exception) -> int | None:
    for attr in ("code", "status_code", "status"):
        value = getattr(error, attr, None)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    match = re.search(r"\b([45]\d\d)\b", str(error))
    return int(match.group(1)) if match else None


def is_daily_quota_error(error: Exception) -> bool:
    text = str(error).lower()
    if "per day" in text or "perday" in text or "requests per day" in text:
        return True
    if "daily quota" in text:
        return True
    return "quota exceeded" in text and bool(re.search(r"retry in \d+h", text))


class GeminiEmbedder:
    """Single-chunk Gemini embedder with pacing, retries and a hard budget."""

    def __init__(
        self,
        client: Any,
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
        dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS,
        max_embeddings: int = DEFAULT_MAX_EMBEDDINGS_PER_RUN,
        rpm: float = DEFAULT_EMBED_RPM,
        max_retries: int = DEFAULT_MAX_EMBED_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        self.client = client
        self.model = model
        self.dimensions = dimensions
        self.max_embeddings = max(0, max_embeddings)
        self.rpm = max(0.0, rpm)
        self.max_retries = max(0, max_retries)
        self.backoff_base = max(0.0, backoff_base)
        self.backoff_max = max(0.0, backoff_max)
        self.sleep_fn = sleep_fn
        self.monotonic_fn = monotonic_fn
        self.rand_fn = rand_fn
        self.used = 0
        self.successful = 0
        self._last_call: float | None = None

    def _pace(self) -> None:
        now = self.monotonic_fn()
        if self.rpm > 0:
            interval = 60.0 / self.rpm
            if self._last_call is not None:
                wait = self._last_call + interval - now
                if wait > 0:
                    self.sleep_fn(wait)
                    now = self.monotonic_fn()
        self._last_call = now

    def embed(self, text: str) -> list[float]:
        if self.used >= self.max_embeddings:
            raise EmbeddingBudgetReached(
                f"Per-run embedding budget reached ({self.used}/{self.max_embeddings})."
            )
        attempt = 0
        while True:
            if self.used >= self.max_embeddings:
                raise EmbeddingBudgetReached(
                    f"Per-run embedding budget reached ({self.used}/{self.max_embeddings})."
                )
            self._pace()
            self.used += 1
            try:
                response = self.client.models.embed_content(
                    model=self.model,
                    contents=text,
                    config=genai_types.EmbedContentConfig(
                        task_type="RETRIEVAL_DOCUMENT",
                        output_dimensionality=self.dimensions,
                    ),
                )
                values = list(response.embeddings[0].values)
                if not values:
                    raise EmbeddingFailed("Embedding service returned an empty vector.")
                self.successful += 1
                return values
            except (EmbeddingFailed, DailyQuotaExceeded, EmbeddingBudgetReached):
                raise
            except Exception as error:  # classify provider errors
                if is_daily_quota_error(error):
                    raise DailyQuotaExceeded(str(error)) from error
                code = _error_code(error)
                transient = code == 429 or (code is not None and 500 <= code <= 599)
                if transient and attempt < self.max_retries:
                    delay = min(self.backoff_max, self.backoff_base * (2**attempt))
                    delay *= 0.5 + self.rand_fn()
                    log.warning(
                        "Embedding transient error (code=%s); retry %d/%d in %.2fs",
                        code,
                        attempt + 1,
                        self.max_retries,
                        delay,
                    )
                    if delay > 0:
                        self.sleep_fn(delay)
                    attempt += 1
                    continue
                if transient:
                    raise EmbeddingTransientError(str(error)) from error
                raise EmbeddingFailed(str(error)) from error


# ---------------------------------------------------------------------------
# Firestore helpers
# ---------------------------------------------------------------------------


def init_firestore() -> Any:
    raw = os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
    path = os.getenv("FIREBASE_CREDENTIALS_PATH", "serviceAccountKey.json")
    if raw:
        app = firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
    elif os.path.exists(path):
        app = firebase_admin.initialize_app(credentials.Certificate(path))
    else:
        raise RuntimeError(
            "No Firebase credentials found. Set FIREBASE_CREDENTIALS_JSON or "
            "FIREBASE_CREDENTIALS_PATH."
        )
    return firestore.client(app)


def state_doc_id(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def chunk_doc_id(url: str, chunk_index: int) -> str:
    return hashlib.sha1(f"{url}#{chunk_index}".encode()).hexdigest()


def load_sync_states(db: Any, config: IngestionConfig) -> dict[str, dict[str, Any]]:
    states: dict[str, dict[str, Any]] = {}
    for snapshot in db.collection(config.state_collection).stream():
        data = snapshot.to_dict() or {}
        url = data.get("url")
        if isinstance(url, str) and url:
            states[url] = data
    return states


def _save_state(
    db: Any, config: IngestionConfig, url: str, data: dict[str, Any], *, merge: bool
) -> None:
    ref = db.collection(config.state_collection).document(state_doc_id(url))
    if merge:
        ref.set({"url": url, **data}, merge=True)
    else:
        ref.set(data)


def _merge_state(
    db: Any, config: IngestionConfig, url: str, fields: dict[str, Any]
) -> None:
    _save_state(db, config, url, fields, merge=True)


# ---------------------------------------------------------------------------
# Queue ordering
# ---------------------------------------------------------------------------


def select_queue(
    entries: dict[str, str | None],
    states: dict[str, dict[str, Any]],
    config: IngestionConfig,
) -> list[tuple[str, str | None]]:
    """Prioritize never-indexed URLs, then changed lastmod, then oldest checked."""
    never_indexed: list[tuple[str, str | None]] = []
    changed: list[tuple[str, str | None]] = []
    rest: list[tuple[str, str | None]] = []

    for url, lastmod in entries.items():
        state = states.get(url)
        indexed = bool(state and state.get("content_hash"))
        if not indexed:
            never_indexed.append((url, lastmod))
        elif lastmod and state is not None and state.get("sitemap_lastmod") != lastmod:
            changed.append((url, lastmod))
        else:
            rest.append((url, lastmod))

    never_indexed.sort(key=lambda item: (item[0]))
    changed.sort(key=lambda item: item[0])
    rest.sort(
        key=lambda item: (
            (states.get(item[0]) or {}).get("last_checked_at") or "",
            item[0],
        )
    )
    ordered = never_indexed + changed + rest
    if config.max_pages <= 0:
        return []
    return ordered[: config.max_pages]


# ---------------------------------------------------------------------------
# Page indexing (chunk diff + reuse + orphan cleanup)
# ---------------------------------------------------------------------------


@dataclass
class PageIndexResult:
    updated: bool
    chunks_total: int
    chunks_embedded: int
    chunks_reused: int
    orphans_deleted: int
    chunk_hashes: list[str]
    chunk_doc_ids: list[str]


def upsert_page(
    db: Any,
    embedder: GeminiEmbedder,
    url: str,
    title: str,
    markdown: str,
    now: str,
    config: IngestionConfig,
) -> PageIndexResult:
    """Incrementally (re)index one page with minimal embedding calls."""
    chunks = chunk_markdown(
        markdown, chunk_size=config.chunk_size, chunk_overlap=config.chunk_overlap
    )
    if not chunks:
        return PageIndexResult(False, 0, 0, 0, 0, [], [])

    collection = db.collection(config.collection)
    existing_by_id: dict[str, dict[str, Any]] = {}
    for snapshot in collection.where("url", "==", url).stream():
        existing_by_id[snapshot.id] = snapshot.to_dict() or {}
    original_ids = set(existing_by_id)

    def reusable(data: dict[str, Any]) -> bool:
        return (
            data.get("content_sha256") is not None
            and data.get(config_vector_field()) is not None
            and data.get("embedding_model") == config.embedding_model
        )

    hash_to_docs: dict[str, list[dict[str, Any]]] = {}
    for data in existing_by_id.values():
        if reusable(data):
            hash_to_docs.setdefault(data["content_sha256"], []).append(data)

    chunk_hashes: list[str] = []
    chunk_doc_ids: list[str] = []
    new_ids: set[str] = set()
    embedded = 0
    reused = 0

    for chunk_index, chunk in enumerate(chunks):
        content_hash = hashlib.sha256(chunk.encode("utf-8")).hexdigest()
        doc_id = chunk_doc_id(url, chunk_index)
        doc_ref = collection.document(doc_id)
        existing_same = existing_by_id.get(doc_id)
        payload: dict[str, Any] | None = None

        if (
            existing_same
            and existing_same.get("content_sha256") == content_hash
            and reusable(existing_same)
        ):
            reused += 1
            existing_by_id[doc_id] = existing_same
        elif hash_to_docs.get(content_hash):
            source = hash_to_docs[content_hash][0]
            payload = {
                "url": url,
                "title": title,
                "chunk_index": chunk_index,
                "content": chunk,
                "content_sha256": content_hash,
                config_vector_field(): source.get(config_vector_field()),
                "embedding_model": config.embedding_model,
                "updated_at": now,
            }
            doc_ref.set(payload)
            existing_by_id[doc_id] = payload
            hash_to_docs[content_hash].append(payload)
            reused += 1
        else:
            vector = embedder.embed(chunk)
            payload = {
                "url": url,
                "title": title,
                "chunk_index": chunk_index,
                "content": chunk,
                "content_sha256": content_hash,
                config_vector_field(): Vector(vector),
                "embedding_model": config.embedding_model,
                "updated_at": now,
            }
            doc_ref.set(payload)
            existing_by_id[doc_id] = payload
            hash_to_docs.setdefault(content_hash, []).append(payload)
            embedded += 1

        chunk_hashes.append(content_hash)
        chunk_doc_ids.append(doc_id)
        new_ids.add(doc_id)

    orphan_ids = original_ids - new_ids
    for orphan_id in sorted(orphan_ids):
        collection.document(orphan_id).delete()

    return PageIndexResult(
        updated=True,
        chunks_total=len(chunks),
        chunks_embedded=embedded,
        chunks_reused=reused,
        orphans_deleted=len(orphan_ids),
        chunk_hashes=chunk_hashes,
        chunk_doc_ids=chunk_doc_ids,
    )


def config_vector_field() -> str:
    return os.getenv("FIRESTORE_VECTOR_FIELD", "embedding").strip() or "embedding"


# ---------------------------------------------------------------------------
# Error state helpers
# ---------------------------------------------------------------------------


def _record_failure(
    db: Any,
    config: IngestionConfig,
    url: str,
    state: dict[str, Any] | None,
    now: str,
) -> None:
    failures = int((state or {}).get("consecutive_failures", 0)) + 1
    _merge_state(
        db,
        config,
        url,
        {"last_checked_at": now, "consecutive_failures": failures},
    )


def _handle_not_found(
    db: Any,
    config: IngestionConfig,
    url: str,
    state: dict[str, Any] | None,
    now: str,
    stats: SyncStats,
) -> None:
    failures = int((state or {}).get("consecutive_failures", 0)) + 1
    if state is not None and failures >= config.not_found_delete_after:
        collection = db.collection(config.collection)
        stale_docs = list(collection.where("url", "==", url).stream())
        for snapshot in stale_docs:
            collection.document(snapshot.id).delete()
        db.collection(config.state_collection).document(state_doc_id(url)).delete()
        stats.orphan_chunks_deleted += len(stale_docs)
        log.info(
            "Removed %d stale chunk(s) for 404/410 URL after %d consecutive runs: %s",
            len(stale_docs),
            failures,
            url,
        )
    else:
        _merge_state(
            db,
            config,
            url,
            {"last_checked_at": now, "consecutive_failures": failures},
        )
        log.warning(
            "Page not found (%d/%d): %s",
            failures,
            config.not_found_delete_after,
            url,
        )


# ---------------------------------------------------------------------------
# Main sync loop
# ---------------------------------------------------------------------------


def run_sync(
    session: requests.Session,
    db: Any,
    embedder: GeminiEmbedder,
    entries: dict[str, str | None],
    config: IngestionConfig,
    *,
    now_fn: Callable[[], str] | None = None,
    stats: SyncStats | None = None,
) -> SyncStats:
    if now_fn is None:
        now_fn = lambda: datetime.now(UTC).isoformat()
    stats = stats or SyncStats()
    stats.embedding_budget = embedder.max_embeddings
    stats.pending_total = len(entries)

    states = load_sync_states(db, config)
    queue = select_queue(entries, states, config)
    stats.pages_queued = len(queue)
    total = len(queue)
    stop_reason: str | None = None

    for idx, (url, lastmod) in enumerate(queue):
        if embedder.used >= embedder.max_embeddings:
            stop_reason = "budget"
            stats.budget_quota_deferred = total - idx
            log.info(
                "Embedding budget already reached (%d/%d); deferring %d page(s).",
                embedder.used,
                embedder.max_embeddings,
                total - idx,
            )
            break

        state = states.get(url)
        now = now_fn()
        try:
            if (
                not config.force
                and state is not None
                and state.get("content_hash")
                and lastmod
                and state.get("sitemap_lastmod") == lastmod
            ):
                _merge_state(
                    db,
                    config,
                    url,
                    {"last_checked_at": now, "consecutive_failures": 0},
                )
                stats.pages_checked += 1
                stats.unchanged_skipped += 1
                continue

            try:
                fetched = fetch_markdown(
                    session, url, min_content_chars=config.min_content_chars
                )
            except PageNotFoundError:
                _handle_not_found(db, config, url, state, now, stats)
                stats.pages_checked += 1
                stats.hard_failures += 1
                continue
            except Exception as error:  # noqa: BLE001 - keep the run going
                log.warning("Fetch failed: %s (%s)", url, error)
                _record_failure(db, config, url, state, now)
                stats.pages_checked += 1
                stats.hard_failures += 1
                continue

            if fetched is None:
                if state is not None:
                    _merge_state(db, config, url, {"last_checked_at": now})
                stats.pages_checked += 1
                stats.unchanged_skipped += 1
                continue

            title, markdown = fetched
            content_hash = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            if state is not None and state.get("content_hash") == content_hash:
                fields: dict[str, Any] = {
                    "last_checked_at": now,
                    "consecutive_failures": 0,
                }
                if lastmod:
                    fields["sitemap_lastmod"] = lastmod
                _merge_state(db, config, url, fields)
                stats.pages_checked += 1
                stats.unchanged_skipped += 1
                continue

            successful_before = embedder.successful
            try:
                result = upsert_page(db, embedder, url, title, markdown, now, config)
            except (EmbeddingBudgetReached, DailyQuotaExceeded) as error:
                stats.new_chunks_embedded += max(
                    0, embedder.successful - successful_before
                )
                stats.budget_quota_deferred = total - idx
                if isinstance(error, DailyQuotaExceeded):
                    stop_reason = "quota"
                    log.warning(
                        "Daily embedding quota exhausted; checkpointing run at %s.",
                        url,
                    )
                else:
                    stop_reason = "budget"
                    log.info(
                        "Embedding budget reached (%d/%d); checkpointing run at %s.",
                        embedder.used,
                        embedder.max_embeddings,
                        url,
                    )
                break
            except Exception as error:  # noqa: BLE001 - keep the run going
                stats.new_chunks_embedded += max(
                    0, embedder.successful - successful_before
                )
                log.error("Indexing failed for %s: %s", url, error)
                _record_failure(db, config, url, state, now)
                stats.pages_checked += 1
                stats.hard_failures += 1
                continue

            stats.new_chunks_embedded += result.chunks_embedded
            stats.orphan_chunks_deleted += result.orphans_deleted
            stats.pages_checked += 1
            if result.updated:
                stats.updated += 1
            else:
                stats.unchanged_skipped += 1

            new_state = {
                "url": url,
                "sitemap_lastmod": lastmod
                if lastmod is not None
                else (state or {}).get("sitemap_lastmod"),
                "content_hash": content_hash,
                "chunk_hashes": result.chunk_hashes,
                "chunk_doc_ids": result.chunk_doc_ids,
                "last_checked_at": now,
                "last_indexed_at": now,
                "consecutive_failures": 0,
            }
            _save_state(db, config, url, new_state, merge=False)
            states[url] = new_state

            if embedder.used >= embedder.max_embeddings and idx + 1 < total:
                stop_reason = "budget"
                stats.budget_quota_deferred = total - (idx + 1)
                log.info(
                    "Embedding budget reached (%d/%d); deferring %d page(s).",
                    embedder.used,
                    embedder.max_embeddings,
                    total - (idx + 1),
                )
                break
        except Exception:
            log.exception("Unexpected error processing %s", url)
            try:
                _record_failure(db, config, url, state, now)
            except Exception:  # noqa: BLE001 - preserve the outer error count
                log.warning("Could not persist failure state for %s", url)
            stats.pages_checked += 1
            stats.hard_failures += 1

    stats.stop_reason = stop_reason
    stats.embeddings_used = embedder.used
    return stats


def determine_exit_code(stats: SyncStats, config: IngestionConfig) -> int:
    if stats.hard_failures > config.hard_failure_threshold:
        log.error(
            "Hard failures (%d) exceeded threshold (%d).",
            stats.hard_failures,
            config.hard_failure_threshold,
        )
        return 1
    if (
        stats.pages_queued > 0
        and stats.pages_checked == 0
        and stats.stop_reason is None
    ):
        log.error(
            "No pages could be processed while %d page(s) were queued.",
            stats.pages_queued,
        )
        return 1
    return 0


def main() -> None:
    stats = SyncStats()
    exit_code = 0
    try:
        config = IngestionConfig.from_env()
        stats.embedding_budget = config.max_embeddings
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            log.error("GEMINI_API_KEY is not set. Aborting.")
            exit_code = 1
        else:
            db = init_firestore()
            client = genai.Client(api_key=api_key)
            embedder = GeminiEmbedder(
                client,
                model=config.embedding_model,
                dimensions=config.embedding_dimensions,
                max_embeddings=config.max_embeddings,
                rpm=config.embed_rpm,
                max_retries=config.max_embed_retries,
                backoff_base=config.backoff_base,
                backoff_max=config.backoff_max,
            )
            session = requests.Session()
            session.headers.update(DEFAULT_HEADERS)

            entries = collect_sitemap_entries(session, config)
            log.info("URLs in scope: %d", len(entries))
            if not entries:
                log.error("No in-scope documentation URLs found in the sitemap.")
                stats.hard_failures += 1
                exit_code = 1
            else:
                stats = run_sync(session, db, embedder, entries, config, stats=stats)
                exit_code = determine_exit_code(stats, config)
                log.info(
                    "Ingestion finished: checked=%d unchanged=%d updated=%d embedded=%d "
                    "orphans_deleted=%d deferred=%d hard_failures=%d stop=%s",
                    stats.pages_checked,
                    stats.unchanged_skipped,
                    stats.updated,
                    stats.new_chunks_embedded,
                    stats.orphan_chunks_deleted,
                    stats.budget_quota_deferred,
                    stats.hard_failures,
                    stats.stop_reason or "completed",
                )
    except Exception:
        log.exception("Sync failed")
        stats.hard_failures += 1
        exit_code = 1
    finally:
        write_summary(stats)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
