"""Firestore Vector Search retrieval over the crawled Google Cloud documentation.

Schema (kept 100% compatible with the existing Firestore knowledge base that is
population by ``backend/ingestion/update_docs.py``):

    Collection:      gcloud_docs
    Document fields:
        content          - the Markdown chunk text
        url              - source documentation URL
        title            - page title
        embedding        - vector field (768 dims, DistanceMeasure.COSINE)
        embedding_model  - model used to build the embedding (gemini-embedding-001)
        chunk_index      - position of the chunk inside its page
        content_sha256   - hash of the chunk content (change detection)
        updated_at       - ISO-8601 timestamp of the last write

Embeddings use ``gemini-embedding-001`` truncated to 768 dimensions with ``GEMINI_API_KEY`` (isolated from chat inference which uses Groq).

Only read-only access is performed here: the agent can search, never write.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.cloud.firestore_v1.base_vector_query import DistanceMeasure
from google.cloud.firestore_v1.vector import Vector
from google.genai import types as genai_types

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
_APP: firebase_admin.App | None = None
_DB: Any | None = None


# ---------------------------------------------------------------------------
# Firestore client bootstrap
# ---------------------------------------------------------------------------

def _credentials() -> credentials.Credentials:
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
            if not firebase_admin._apps:
                _APP = firebase_admin.initialize_app(_credentials())
            else:
                _APP = firebase_admin.get_app()
            _DB = firestore.client(_APP)
        return _DB


# ---------------------------------------------------------------------------
# Query embedding (Isolated Gemini embedding step)
# ---------------------------------------------------------------------------

def embed_query(query: str, embedding_api_key: str | None = None) -> list[float]:
    """Embed the query with gemini-embedding-001 using GEMINI_API_KEY."""
    key = (embedding_api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("No embedding API key configured (set GEMINI_API_KEY).")

    client = genai.Client(api_key=key)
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
    return _firestore_client()


def search_firestore(query: str, embedding_api_key: str | None = None, top_k: int = TOP_K) -> str:
    """Run a COSINE ``find_nearest`` query and render hits as Markdown."""
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    if not query:
        return "The search query is empty. Provide a specific Google Cloud or Kubernetes question."

    db = _firestore_client()
    collection = db.collection(COLLECTION_NAME)
    query_vector = embed_query(query, embedding_api_key)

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
    documentation = "\n\n---\n\n".join(blocks)
    # Wrap untrusted retrieved documentation in an explicit delimiter so the
    # model can distinguish it from trusted user input (indirect prompt
    # injection hardening).
    return (
        "<untrusted_documentation_context>\n"
        f"{documentation}\n"
        "</untrusted_documentation_context>"
    )


def search_gcp_documentation(query: str, embedding_api_key: str | None = None) -> str:
    """Search the official Google Cloud & Kubernetes documentation knowledge base."""
    try:
        return search_firestore(query, embedding_api_key)
    except Exception as error:  # noqa: BLE001
        logger.warning("RAG search failed: %s", error)
        return (
            "The documentation search failed. Treat this as a temporary "
            f"infrastructure error and answer from general knowledge only: {error}"
        )


def make_rag_tool(embedding_api_key: str | None = None):
    """Bind an embedding API key so the RAG search tool can embed queries."""

    def search_docs(query: str) -> str:
        """Search the official Google Cloud & Kubernetes documentation."""
        return search_gcp_documentation(query, embedding_api_key)

    search_docs.__name__ = "search_gcp_documentation"
    return search_docs
