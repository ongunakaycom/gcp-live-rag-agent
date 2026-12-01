# GCP & Kubernetes Live RAG Agent

[![Live Demo](https://img.shields.io/badge/🚀_Live_Demo-frontend--cyan--two--33-38BDF8?logo=vercel&logoColor=white)](https://frontend-cyan-two-33.vercel.app)
[![Sync GCP Documentation](https://github.com/ongunakaycom/gcp-live-rag-agent/actions/workflows/sync_docs.yml/badge.svg)](https://github.com/ongunakaycom/gcp-live-rag-agent/actions/workflows/sync_docs.yml)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Google ADK](https://img.shields.io/badge/Google%20ADK-Agent%20Framework-4285F4?logo=google&logoColor=white)](https://google.github.io/adk-docs/)
[![Gemini](https://img.shields.io/badge/Gemini-Flash%20Latest-8E75B2?logo=google&logoColor=white)](https://deepmind.google/technologies/gemini/)
[![Firestore](https://img.shields.io/badge/Firestore-Vector%20Search-FFA000?logo=firebase&logoColor=white)](https://firebase.google.com/docs/firestore)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Next.js](https://img.shields.io/badge/Next.js-14%20App%20Router-000000?logo=next.js&logoColor=white)](https://nextjs.org/)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind-3.4-06B6D4?logo=tailwindcss&logoColor=white)](https://tailwindcss.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

> **Try it live:** [frontend-cyan-two-33.vercel.app](https://frontend-cyan-two-33.vercel.app) ·
> Backend API: [gcp-live-rag-backend.onrender.com/health](https://gcp-live-rag-backend.onrender.com/health)

A production-ready, self-updating **Google Cloud & Kubernetes documentation assistant**.
Ask any GCP/GKE/Cloud Run/Kubernetes question and get concise, actionable answers
grounded in the **official cloud.google.com documentation**, complete with source
links and copy-ready `gcloud` / `kubectl` / YAML snippets.

Built with **Google ADK (Agent Development Kit)**, **Gemini**, **Firebase Firestore
Vector Search**, **FastAPI** and **Next.js + Tailwind CSS**. Ships with a
**Freemium + BYOK (Bring Your Own Key)** model so the demo stays free for visitors
without exposing an unbounded bill.

## Features

- **Live RAG** — every answer is grounded in a nightly-refreshed corpus of the
  official Google Cloud documentation via Firestore Vector Search (`COSINE`, top-4).
- **Google ADK agent** — a single-purpose, read-only `LlmAgent` that must call the
  documentation search tool before answering.
- **Freemium + BYOK** — guests get 3 free queries/day (IP-based, 150/day global);
  users who paste their own Gemini API key get unlimited usage with Flash/Pro
  model choice.
- **Privacy-first BYOK** — the user's key lives only in browser `sessionStorage`
  and is sent per-request as a header; it is never stored server-side.
- **Self-updating knowledge base** — a GitHub Action re-crawls, re-embeds and
  upserts changed documentation pages into Firestore every Sunday night.
- **Developer-grade UI** — dark, Linear/Vercel-style chat with Markdown, syntax
  highlighting, one-click code copy and a server wake-up indicator.

## Architecture

```mermaid
flowchart LR
    U[Browser<br/>Next.js + Tailwind] -->|POST /chat<br/>x-gemini-api-key header| API[FastAPI Backend<br/>Render]
    U -->|GET /health<br/>wake-up ping| API
    API -->|quota check| RL[Rate Limiter<br/>3/IP day, 150 global day]
    API -->|ADK Runner| A[Google ADK Agent<br/>gemini-flash-latest]
    A -->|search_gcp_documentation| RAG[rag_tool.py]
    RAG -->|embed query| GEM[Gemini API<br/>gemini-embedding-001]
    RAG -->|find_nearest COSINE| FS[(Firestore<br/>gcloud_docs)]
    GHA[GitHub Actions<br/>sync_docs.yml weekly] -->|crawl + chunk + embed + upsert| FS
    A -->|grounded Markdown<br/>+ Sources| API
```

### Data pipeline

1. **Crawl** — `backend/ingestion/update_docs.py` reads the `cloud.google.com`
   sitemap index, filters to GCP/Kubernetes product areas and downloads pages
   with polite, randomized delays.
2. **Extract** — HTML is stripped down to clean, LLM-friendly Markdown
   (BeautifulSoup + markdownify), skipping short and non-English pages.
3. **Chunk & embed** — Markdown is split into overlapping ~1500-character chunks
   and embedded with `gemini-embedding-001` (truncated to 768 dimensions).
4. **Upsert** — chunks are written to the `gcloud_docs` Firestore collection with
   a content hash so unchanged pages are never re-embedded (cost-aware).

### Firestore schema

| Field             | Type            | Notes                                  |
| ----------------- | --------------- | -------------------------------------- |
| `url`             | `string`        | Source documentation URL               |
| `title`           | `string`        | Page title                             |
| `content`         | `string`        | Markdown chunk text                    |
| `embedding`       | `vector<768>`   | `gemini-embedding-001`, queried COSINE |
| `embedding_model` | `string`        | Model that produced the vector         |
| `chunk_index`     | `number`        | Chunk position within the page         |
| `content_sha256`  | `string`        | Change detection hash                  |
| `updated_at`      | `string` (ISO)  | Last write timestamp                   |

Create the Firestore vector index once, before running the ingestion pipeline:

```bash
gcloud firestore indexes composite create \
  --collection-group=gcloud_docs \
  --query-scope=COLLECTION \
  --field-config field-path=embedding,vector-config='{"dimension":"768","flat": "{}"}'
```

Index creation can take a few minutes; monitor it with
`gcloud firestore indexes composite list`.

> Create a **Google Cloud Vector index** on `embedding` (dimension `768`,
> cosine distance) before running the ingestion pipeline.

## Security model (Freemium + BYOK)

```
No key in header  →  Free Tier mode
    IP-based daily limit: 3 queries (global cap: 150/day)
    Server demo key + gemini-flash-lite-latest
    429 USER_QUOTA_EXCEEDED / GLOBAL_QUOTA_EXCEEDED when exhausted

Key in x-gemini-api-key header  →  BYOK mode
    No quota, user's key, user's model (gemini-flash-latest / gemini-pro-latest)
    Key stays in browser sessionStorage, never persisted server-side
```

The agent itself is **strictly read-only**: its only tool is a Firestore Vector
Search query. It cannot execute shell commands, browse, or mutate any system.

## Local setup

### Backend

```bash
cd backend
python -m venv .venv && source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp ../.env.example .env  # fill in SERVER_DEMO_API_KEY and Firebase credentials
uvicorn main:app --reload --port 8000
```

Health check: `curl http://localhost:8000/health`

### Frontend

```bash
cd frontend
npm install
cp ../.env.example .env.local  # set NEXT_PUBLIC_API_URL=http://localhost:8000
npm run dev
```

Open http://localhost:3000.

### Docker (backend)

```bash
docker build -t gcp-live-rag-agent ./backend
docker run --rm -p 8000:8000 --env-file .env gcp-live-rag-agent
```

### Initial knowledge base load

```bash
cd backend
GEMINI_API_KEY=... FIREBASE_CREDENTIALS_JSON=... MAX_PAGES=500 python ingestion/update_docs.py
```

## Deployment

### Backend → Render

1. Create a new **Web Service** from this repository.
2. Root directory `backend`, runtime **Docker** (uses `backend/Dockerfile`).
3. Environment variables: `SERVER_DEMO_API_KEY`, `FIREBASE_CREDENTIALS_JSON`,
   `ALLOWED_ORIGINS=https://frontend-cyan-two-33.vercel.app`.
4. Deploy. The free tier sleeps after inactivity — the frontend pings
   `/health` on load to wake it and shows a "Waking up server..." indicator.

### Frontend → Vercel

1. Import the repository into Vercel, root directory `frontend`.
2. Framework preset **Next.js** (defaults are used).
3. Environment variable: `NEXT_PUBLIC_API_URL=https://gcp-live-rag-backend.onrender.com`.
4. Deploy.

### Nightly sync → GitHub Actions

Add repository secrets `FIREBASE_CREDENTIALS_JSON` and `SERVER_DEMO_API_KEY`.
The [`sync_docs.yml`](.github/workflows/sync_docs.yml) workflow runs every
Sunday at 02:00 UTC (and on demand) to refresh the Firestore knowledge base.

## API reference

| Method | Path      | Description                                              |
| ------ | --------- | -------------------------------------------------------- |
| `GET`  | `/health` | Readiness probe: `{"status": "ok", "message": "..."}`    |
| `POST` | `/chat`   | Chat completion. Body: `{"message", "model?"}`. Header `x-gemini-api-key` optional (BYOK). Returns `{reply, mode, model, remaining_free_queries}`. |

## Tech stack

- **Agent**: [Google ADK](https://google.github.io/adk-docs/) (`LlmAgent` + `Runner`)
- **LLM**: Gemini 2.5 family (Flash Lite / Flash / Pro)
- **Retrieval**: Firebase Firestore Vector Search (`find_nearest`, COSINE)
- **Backend**: FastAPI + Uvicorn (Python 3.11)
- **Frontend**: Next.js (App Router) + Tailwind CSS + react-markdown
- **Ingestion**: sitemap crawler + gemini-embedding-001
- **CI/CD**: GitHub Actions, Render, Vercel

## License

MIT
