"""Firestore Vector Search retrieval over the crawled Google Cloud documentation.

Schema (kept 100% compatible with the existing Firestore knowledge base that is
populated by ``backend/ingestion/update_docs.py``):

    Collection:      gcloud_docs
    Document fields:
        content          - the Markdown chunk text
        url              - source documentation URL
        title            - page title
        embedding        - vector field (768 dims, DistanceMeasure.COSINE)
        embedding_model  - model used to build the embedding (text-embedding-004)
        chunk_index      - position of the chunk inside its page
        content_sha256   - hash of the chunk content (change detection)
        updated_at       - ISO-8601 timestamp of the last write

Embeddings use ``gemini-embedding-001`` truncated to 768 dimensions to match
the Firestore vector index.

Only read-only access is performed here: the agent can search, never write.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_vector_query import DistanceMeasure
from google.cloud.firestore_v1.vector import Vector
from google.genai import types as genai_types
from google import genai

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Firestore schema constants (mirrors ingestion/update_docs.py)
# ---------------------------------------------------------------------------

COLLECTION_NAME = os.getenv("FIRESTORE_COLLECTION", "gcloud_docs")
VECTOR_FIELD = os.getenv("FIRESTORE_VECTOR_FIELD", "embedding")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIMENSIONS = int(os.getenv("EMBEDDING_DIMENSIONS", "768"))

CONTENT_FIELD = "content"
URL_FIELD = "url"
TITLE_FIELD = "title"
EMBEDDING_MODEL_FIELD = "embedding_model"

TOP_K = 4
MAX_SNIPPET_CHARS = 4000
MAX_QUERY_CHARS = 400

_LOCK = threading.Lock()
_APP: Optional[firebase_admin.App] = None
_DB: Optional[Any] = None


# ---------------------------------------------------------------------------
# Firestore client bootstrap
# ---------------------------------------------------------------------------

def _credentials() -> credentials.Credentials:
    """Build Firebase credentials from the environment or a local key file.

    Priority:
        1. FIREBASE_CREDENTIALS_JSON   - full service-account JSON as a string
        2. FIREBASE_CREDENTIALS_PATH   - path to a service-account JSON file
        3. ./serviceAccountKey.json    - local development default
    """
    raw = os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
    if raw:
        return credentials.Certificate(json.loads(raw))

    path = os.getenv("FIREBASE_CREDENTIALS_PATH", "serviceAccountKey.json")
    if Path(path).exists():
        return credentials.Certificate(path)

    raise RuntimeError(
        "No Firebase credentials found. Set FIREBASE_CREDENTIALS_JSON (service "
        "account JSON) or place a serviceAccountKey.json file next to the app."
    )


def _firestore_client() -> Any:
    global _APP, _DB
    with _LOCK:
        if _DB is None:
            if not firebase_admin._apps:  # noqa: SLF001 - idempotent init
                _APP = firebase_admin.initialize_app(_credentials())
            else:
                _APP = firebase_admin.get_app()
            _DB = firestore.client(_APP)
        return _DB


# ---------------------------------------------------------------------------
# Query embedding
# ---------------------------------------------------------------------------

def embed_query(query: str, api_key: str) -> list[float]:
    """Embed the query with the same model and dimensionality as ingestion."""
    client = genai.Client(api_key=api_key)
    response = client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=query,
        config=genai_types.EmbedContentConfig(
            task_type="RETRIEVAL_QUERY",
            output_dimensionality=EMBEDDING_DIMENSIONS,
        ),
    )
    values = list(response.embeddings[0].values)
    if not values:
        raise RuntimeError("Embedding service returned an empty vector.")
    return values


# ---------------------------------------------------------------------------
# Vector search
# ---------------------------------------------------------------------------

def _doc_to_hit(snapshot: Any) -> dict[str, Any]:
    data = snapshot.to_dict() or {}
    content = str(data.get(CONTENT_FIELD, "")).strip()
    if len(content) > MAX_SNIPPET_CHARS:
        content = content[:MAX_SNIPPET_CHARS] + " ..."
    return {
        "content": content,
        "url": str(data.get(URL_FIELD, "")),
        "title": str(data.get(TITLE_FIELD, "Untitled")),
        "embedding_model": str(data.get(EMBEDDING_MODEL_FIELD, "")),
    }


def get_firestore_client() -> Any:
    """Shared Firestore client (also used by the persistent rate limiter)."""
    return _firestore_client()


def search_firestore(query: str, api_key: str, top_k: int = TOP_K) -> str:
    """Run a COSINE ``find_nearest`` query and render hits as Markdown."""
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    if not query:
        return "The search query is empty. Provide a specific Google Cloud or Kubernetes question."

    db = _firestore_client()
    collection = db.collection(COLLECTION_NAME)
    query_vector = embed_query(query, api_key)

    vector_query = collection.find_nearest(
        vector_field=VECTOR_FIELD,
        query_vector=Vector(query_vector),
        distance_measure=DistanceMeasure.COSINE,
        limit=max(1, min(top_k, 10)),
    )

    hits = [_doc_to_hit(snapshot) for snapshot in vector_query.stream()]
    hits = [hit for hit in hits if hit["content"]]

    if not hits:
        return (
            "No relevant documentation was found in the knowledge base for this "
            "query. Try naming the exact service, error code or CLI flag."
        )

    blocks = []
    for index, hit in enumerate(hits, start=1):
        blocks.append(
            f"### Result {index}: {hit['title']}\n\n"
            f"{hit['content']}\n\n"
            f"Source URL: {hit['url']}"
        )
    return "\n\n---\n\n".join(blocks)


def search_gcp_documentation(query: str, api_key: str) -> str:
    """Search the official Google Cloud & Kubernetes documentation knowledge base.

    This read-only tool runs a Firestore Vector Search (COSINE, limit=4) over
    the crawled cloud.google.com corpus and returns the most relevant Markdown
    passages together with their source URLs.

    Args:
        query: A focused search query, ideally containing the service name,
            error code or CLI flag (e.g. "GKE workload identity 403 error").
        api_key: The Gemini API key used to embed the query. In free-tier mode
            this is the server demo key; in BYOK mode it is the user's key.

    Returns:
        Markdown text with the top matching documentation excerpts. Each block
        includes the passage content and its source URL under "Source URL:".
    """
    try:
        return search_firestore(query, api_key)
    except Exception as error:  # noqa: BLE001 - surfaced verbatim to the agent
        logger.warning("RAG search failed: %s", error)
        return (
            "The documentation search failed. Treat this as a temporary "
            f"infrastructure error and answer from general knowledge only: {error}"
        )


def make_rag_tool(api_key: str):
    """Bind a Gemini API key so the agent never handles credentials itself."""

    def search_docs(query: str) -> str:
        """Search the official Google Cloud & Kubernetes documentation.

        Call this tool FIRST, before answering. Pass one focused query that
        contains the product name, error code or CLI flag. Returns the most
        relevant documentation passages with their source URLs.
        """
        return search_gcp_documentation(query, api_key)

    search_docs.__name__ = "search_gcp_documentation"
    return search_docs
