"""Self-updating ingestion pipeline for the GCP & Kubernetes knowledge base.

Pipeline (ported and cleaned from the crawl_gcloud_docs project):
    1. Discover Google Cloud documentation URLs from the sitemap index.
    2. Crawl each page (rate-limit friendly, resumable, change-aware).
    3. Extract clean Markdown (trafilatura / markdownify).
    4. Chunk the Markdown into overlapping passages.
    5. Embed each chunk with gemini-embedding-001 (768 dimensions).
    6. Upsert into the Firestore collection used by agent/rag_tool.py.

Firestore document schema (must stay in sync with rag_tool.py):
    Collection: gcloud_docs
    Fields: content, url, title, embedding (vector), embedding_model,
            chunk_index, content_sha256, updated_at

Credentials are read from environment variables only:
    FIREBASE_CREDENTIALS_JSON  - service account JSON (string), or
    FIREBASE_CREDENTIALS_PATH  - path to the service account file
    GEMINI_API_KEY             - key used for embedding generation
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse
from xml.etree import ElementTree as ET

import firebase_admin
import requests
import urllib3
from bs4 import BeautifulSoup
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.vector import Vector
from google import genai
from google.genai import types as genai_types
from markdownify import markdownify as md

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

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
NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
ALLOWED_HOSTS = ("cloud.google.com", "docs.cloud.google.com")

# Focus on the GCP + Kubernetes documentation areas that the RAG agent serves.
CRAWL_PREFIXES = (
    "/kubernetes-engine", "/run", "/cloud-run", "/compute", "/gke",
    "/cloud-functions", "/appengine", "/batch", "/storage", "/cloud-sql",
    "/alloydb", "/iam", "/secret-manager", "/kms", "/artifact-registry",
    "/cloud-build", "/deploy", "/config-connector", "/anthos",
    "/architecture", "/docs",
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

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

MIN_CONTENT_CHARS = 200
CHUNK_SIZE = 1500
CHUNK_OVERLAP = 200
MAX_PAGES = int(os.getenv("MAX_PAGES", "200"))
CRAWL_DELAY_SECONDS = float(os.getenv("CRAWL_DELAY", "0.5"))
EMBED_BATCH_DELAY_SECONDS = float(os.getenv("EMBED_DELAY", "0.2"))

COLLECTION_NAME = os.getenv("FIRESTORE_COLLECTION", "gcloud_docs")
VECTOR_FIELD = os.getenv("FIRESTORE_VECTOR_FIELD", "embedding")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIMENSIONS = int(os.getenv("EMBEDDING_DIMENSIONS", "768"))

# ---------------------------------------------------------------------------
# Sitemap discovery
# ---------------------------------------------------------------------------


def _parse_locs(body: bytes) -> list[str]:
    try:
        root = ET.fromstring(body)
        locs = [loc.text.strip() for loc in root.findall(".//sm:loc", NS)]
        if locs:
            return locs
    except ET.ParseError:
        pass
    return LOC_REGEX.findall(body.decode("utf-8", errors="ignore"))


def clean_url(url: str) -> Optional[str]:
    if not url:
        return None
    lower = url.lower()
    if "hl=" in lower or LANG_CODES.search(lower):
        return None
    parsed = urlparse(url)
    if parsed.netloc not in ALLOWED_HOSTS:
        return None
    if not parsed.path.startswith(tuple(p for p in CRAWL_PREFIXES)):
        return None
    if SKIP_PATTERNS.search(url):
        return None
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def collect_urls(session: requests.Session, limit: int) -> list[str]:
    log.info("Fetching sitemap index: %s", SITEMAP_INDEX)
    response = session.get(SITEMAP_INDEX, timeout=20, verify=False)
    response.raise_for_status()
    children = _parse_locs(response.content)
    log.info("Found %d child sitemap(s)", len(children))

    urls: set[str] = set()
    for index, child in enumerate(children, start=1):
        if len(urls) >= limit:
            break
        try:
            res = session.get(child, timeout=20, verify=False)
            if res.status_code != 200:
                continue
            for loc in _parse_locs(res.content):
                cleaned = clean_url(loc)
                if cleaned:
                    urls.add(cleaned)
        except Exception as error:  # noqa: BLE001 - one bad sitemap must not stop the run
            log.warning("Sitemap failed (%s): %s", child, error)
        if index % 20 == 0:
            log.info("Sitemap progress: %d/%d, %d URL(s) collected", index, len(children), len(urls))
        time.sleep(CRAWL_DELAY_SECONDS)
    return sorted(urls)[:limit]


# ---------------------------------------------------------------------------
# HTML -> Markdown
# ---------------------------------------------------------------------------


def fetch_markdown(session: requests.Session, url: str) -> Optional[tuple[str, str]]:
    """Fetch a page and return (title, markdown), or None when not usable."""
    try:
        response = session.get(url, timeout=25, verify=False, allow_redirects=True)
    except Exception as error:  # noqa: BLE001
        log.warning("Fetch failed: %s (%s)", url, error)
        return None
    if response.status_code != 200:
        log.info("Skipped (%s): %s", response.status_code, url)
        return None
    if "html" not in response.headers.get("Content-Type", "").lower():
        return None

    html = response.text
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    else:
        h1 = soup.find("h1")
        title = h1.get_text(strip=True) if h1 else "Untitled"

    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "iframe"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body
    markdown = md(str(main or soup), heading_style="ATX", bullets="-", strip=["img"])

    if len(markdown.strip()) < MIN_CONTENT_CHARS:
        log.info("Skipped (too short): %s", url)
        return None
    return title, markdown


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def chunk_markdown(text: str) -> list[str]:
    """Split Markdown into overlapping, paragraph-aligned chunks."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(current) + len(paragraph) + 2 <= CHUNK_SIZE:
            current = f"{current}\n\n{paragraph}".strip()
            continue
        if current:
            chunks.append(current)
        if len(paragraph) > CHUNK_SIZE:
            step = CHUNK_SIZE - CHUNK_OVERLAP
            for start in range(0, len(paragraph), step):
                chunks.append(paragraph[start : start + CHUNK_SIZE].strip())
            current = ""
        else:
            current = paragraph
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if len(chunk) >= 80]


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


def embed_chunks(client: genai.Client, chunks: list[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for index, chunk in enumerate(chunks, start=1):
        response = client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=chunk,
            config=genai_types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=EMBEDDING_DIMENSIONS,
            ),
        )
        vectors.append(list(response.embeddings[0].values))
        log.debug("Embedded chunk %d/%d", index, len(chunks))
        time.sleep(EMBED_BATCH_DELAY_SECONDS)
    return vectors


# ---------------------------------------------------------------------------
# Firestore upsert
# ---------------------------------------------------------------------------


def init_firestore() -> Any:  # noqa: ANN401 - returns a firestore.Client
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


def upsert_page(db: Any, client: genai.Client, url: str, title: str, markdown: str) -> int:
    """(Re)index one page. Returns the number of chunks written."""
    existing_hashes = {
        doc.to_dict().get("content_sha256")
        for doc in db.collection(COLLECTION_NAME)
        .where("url", "==", url)
        .stream()
    }

    chunks = chunk_markdown(markdown)
    written = 0
    now = datetime.now(timezone.utc).isoformat()

    for chunk_index, chunk in enumerate(chunks):
        content_hash = hashlib.sha256(chunk.encode("utf-8")).hexdigest()
        if content_hash in existing_hashes:
            log.info("Unchanged chunk %d: %s", chunk_index, url)
            continue

        vectors = embed_chunks(client, [chunk])
        doc_id = hashlib.sha1(f"{url}#{chunk_index}".encode("utf-8")).hexdigest()
        db.collection(COLLECTION_NAME).document(doc_id).set(
            {
                "url": url,
                "title": title,
                "chunk_index": chunk_index,
                "content": chunk,
                "content_sha256": content_hash,
                VECTOR_FIELD: Vector(vectors[0]),
                "embedding_model": EMBEDDING_MODEL,
                "updated_at": now,
            }
        )
        existing_hashes.add(content_hash)
        written += 1

    if written:
        log.info("Indexed %d chunk(s) for %s", written, url)
    return written


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        log.error("GEMINI_API_KEY is not set. Aborting.")
        sys.exit(1)

    db = init_firestore()
    genai_client = genai.Client(api_key=api_key)
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)

    urls = collect_urls(session, MAX_PAGES)
    log.info("URLs in scope: %d", len(urls))
    if not urls:
        log.warning("Nothing to ingest.")
        return

    pages_indexed = 0
    chunks_written = 0
    for position, url in enumerate(urls, start=1):
        log.info("[%d/%d] Processing: %s", position, len(urls), url)
        result = fetch_markdown(session, url)
        if result is None:
            continue
        title, markdown = result
        try:
            chunks_written += upsert_page(db, genai_client, url, title, markdown)
            pages_indexed += 1
        except Exception as error:  # noqa: BLE001 - keep the run going
            log.error("Indexing failed for %s: %s", url, error)
        time.sleep(CRAWL_DELAY_SECONDS)

    log.info(
        "Ingestion finished: %d page(s) indexed, %d chunk(s) written to '%s'.",
        pages_indexed, chunks_written, COLLECTION_NAME,
    )
    if pages_indexed == 0 and chunks_written == 0:
        log.error(
            "No pages were indexed. Check the embedding model name, the API "
            "key and the vector index before the next run."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
