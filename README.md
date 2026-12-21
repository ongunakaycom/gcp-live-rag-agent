# GCP & Kubernetes Live RAG Agent

[![Live Demo](https://img.shields.io/badge/🚀_Live_Demo-frontend--cyan--two--33-38BDF8?logo=vercel&logoColor=white)](https://frontend-cyan-two-33.vercel.app)
[![Sync GCP Documentation](https://github.com/ongunakaycom/gcp-live-rag-agent/actions/workflows/sync_docs.yml/badge.svg)](https://github.com/ongunakaycom/gcp-live-rag-agent/actions/workflows/sync_docs.yml)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Cloudflare AI](https://img.shields.io/badge/LLM%20%2B%20Embeddings-Workers%20AI-F38020?logo=cloudflare&logoColor=white)](https://developers.cloudflare.com/workers-ai/)
[![Cloudflare Embeddings](https://img.shields.io/badge/Embeddings-embeddinggemma--2-F38020?logo=cloudflare&logoColor=white)](https://developers.cloudflare.com/workers-ai/models/embeddinggemma-2/)
[![Firestore](https://img.shields.io/badge/Firestore-Vector%20Search-FFA000?logo=firebase&logoColor=white)](https://firebase.google.com/docs/firestore)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Next.js](https://img.shields.io/badge/Next.js-16.5.3-000000?logo=next.js&logoColor=white)](https://nextjs.org/)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind-4.3.5-06B6D4?logo=tailwindcss&logoColor=white)](https://tailwindcss.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

> **Try it live:** [frontend-cyan-two-33.vercel.app](https://frontend-cyan-two-33.vercel.app) ·
> Backend API: [gcp-live-rag-backend.onrender.com/health](https://gcp-live-rag-backend.onrender.com/health)

A production-ready, self-updating **Google Cloud & Kubernetes documentation assistant**.
Ask any GCP/GKE/Cloud Run/Kubernetes question and get concise, actionable answers
grounded in the **official cloud.google.com documentation**, complete with source
links and copy-ready `gcloud` / `kubectl` / YAML snippets.

Built with **Cloudflare Workers AI** (chat/completion + RAG embeddings, free
tier), **Firebase Firestore Vector Search**, **FastAPI** and **Next.js + Tailwind
CSS**. Chat uses `@cf/openai/gpt-oss-20b`; RAG documents/queries use
`@cf/google/embeddinggemma-2`.

Ships with **mandatory email verification** (no authenticated access until the
address is verified), **transactional email via Google Workspace SMTP**, and a
**free tier** (20 queries/day per browser id, IP-shielded, 60/IP, 200/day global —
tuned to stay within the shared 10,000 Neurons/day Workers AI free allocation).

## Features

- **Live RAG** — every answer is grounded in a nightly-refreshed corpus of the
  official Google Cloud documentation via Firestore Vector Search (`COSINE`, top-4).
- **Cloudflare Workers AI assistant** — chat/completion runs on
  `@cf/openai/gpt-oss-20b` (free tier, server-managed `CLOUDFLARE_ACCOUNT_ID` +
  `CLOUDFLARE_API_TOKEN`). No end-user API keys, no BYOK.
- **Mandatory email verification** — accounts are created unverified; `/chat`
  returns `403 EMAIL_NOT_VERIFIED` until the address is confirmed via a
  single-use, time-limited token (stored hashed, never plaintext). Resend is
  rate-limited (60 s cooldown).
- **Transactional email** — verification emails and admin new-account notifications
  are sent via Google Workspace SMTP (`smtp.gmail.com:587` STARTTLS). Secrets
  are never logged or emailed; email failures never crash signup.
- **Admin new-account notifications** — non-sensitive metadata (email, user id,
  UTC creation timestamp, verification status) is sent to `ADMIN_NOTIFY_EMAIL`
  (`info@ongunakay.com` by default) on every signup.
- **Free tier quotas** — 20 queries/day per browser id, 60/IP, 200/day global,
  enforced server-side with quota refund on agent failure; sized for the shared
  10,000 Neurons/day Workers AI budget (chat + embeddings).
- **Google Sign-In** — `POST /auth/google` verifies a Google ID token
  (`google-auth`), links or creates a verified account (`google_sub`),
  and issues a JWT. Google OIDC tokens arrive with `email_verified=true`,
  so Google accounts sign in immediately without SMTP verification. The
  frontend renders a "Continue with Google" button when
  `NEXT_PUBLIC_GOOGLE_CLIENT_ID` is set.
- **Self-updating knowledge base** — a quota-budgeted GitHub Action
  incrementally re-crawls a curated corpus (up to 500 high-value GCP/Kubernetes
  URLs), caches child sitemaps in Firestore, re-embeds only changed chunks and
  upserts documentation pages into Firestore daily (resumable across runs), with
  staleness/failure health snapshots.
- **Developer-grade UI** — dark, Linear/Vercel-style chat with Markdown, syntax
  highlighting, one-click code copy and a server wake-up indicator.

## Architecture

```mermaid
flowchart LR
    U[Browser<br/>Next.js + Tailwind] -->|POST /chat<br/>Authorization: Bearer| API[FastAPI Backend<br/>Render]
    U -->|GET /health<br/>wake-up ping| API
    U -->|POST /auth/*<br/>signup, login, verify| API
    API -->|verify token| DB[(MongoDB<br/>users + quotas + tokens)]
    API -->|quota check| QL[Quota Service<br/>20/user day, 60/IP day, 200 global day]
    API -->|chat completion| GQ[Cloudflare Workers AI<br/>gpt-oss-20b]
    GQ -->|system instruction + message| API
    API -->|embed query| CF[Cloudflare Workers AI<br/>embeddinggemma-2, 768d]
    CF -->|find_nearest COSINE| FS[(Firestore<br/>gcloud_docs)]
    GHA[GitHub Actions<br/>sync_docs.yml daily] -->|curated crawl + budgeted embed| CF
    GHA -->|incremental upsert + sync state/status| FS
    GHA[GitHub Actions<br/>ci.yml on push] -->|pytest backend| T[Test results]
    API -->|grounded Markdown<br/>+ Sources| U
    SMTP[Google Workspace SMTP<br/>smtp.gmail.com:587] -->|verify + admin notify| API
```

### Data pipeline

1. **Crawl** — `backend/ingestion/update_docs.py` reads the `cloud.google.com`
   sitemap index, filters to GCP/Kubernetes product areas and caches parsed
   child sitemaps in `rag_sitemap_cache` (reused on matching index `lastmod`
   and conditional `ETag`/`Last-Modified` `304` responses) so daily runs do not
   redownload gigabytes of unchanged sitemap XML. Pages are fetched with polite
   delays and full TLS certificate verification.
2. **Curate** — the in-scope corpus is capped at `MAX_CORPUS_URLS` (default
   `500`). Already-indexed URLs are retained first, then remaining slots are
   filled round-robin across high-value products (GKE, Cloud Run, Compute,
   Storage, Cloud SQL, IAM, Secret Manager, …), shallow pages first.
3. **Incremental skip** — per-URL sync metadata in `rag_sync_state` stores
   `lastmod`, embedding model, page content hash and chunk hashes. Pages whose
   sitemap `lastmod` matches (with the same embedding model) are skipped without
   fetching; pages whose cleaned Markdown hash is unchanged spend **0 embedding
   calls**.
4. **Extract** — HTML is stripped down to clean, LLM-friendly Markdown
   (BeautifulSoup + markdownify), skipping short and non-English pages.
5. **Chunk & diff** — Markdown is split into overlapping ~1500-character chunks.
   Only new/modified chunks are embedded; unchanged chunks are reused (even if
   shifted) and orphaned chunk documents from previous versions are deleted.
6. **Budgeted embed** — chunks are embedded with Cloudflare Workers AI
   `@cf/google/embeddinggemma-2` (768 dimensions, free 10,000 Neurons/day ≈ 65M
   tokens/day) using the model's `title: … | text: …` document prefix under
   `MAX_EMBEDDINGS_PER_RUN` (default `750`), gentle RPM pacing and
   exponential backoff/jitter on transient `429`/`5xx` errors. Reaching the
   budget or daily quota checkpoints cleanly and resumes next run.
7. **Queue & upsert** — never-indexed URLs go first, then changed `lastmod`,
   then oldest `last_checked_at`; chunks are written to `gcloud_docs` and URLs
   returning `404`/`410` for 3 consecutive runs have stale chunks removed.
8. **Health** — each run persists a `rag_sync_status/current` snapshot
   (indexed, never-indexed, stale > 14 days, failing pages, sitemap cache
   hits/fetches) and emits GitHub Actions warning annotations for staleness,
   failing pages and excessive hard failures.

### Firestore schema

Chunk collection `gcloud_docs`:

| Field             | Type            | Notes                                  |
| ----------------- | --------------- | -------------------------------------- |
| `url`             | `string`        | Source documentation URL               |
| `title`           | `string`        | Page title                             |
| `content`         | `string`        | Markdown chunk text                    |
| `embedding`       | `vector<768>`   | `embeddinggemma-2`, queried COSINE     |
| `embedding_model` | `string`        | Model that produced the vector         |
| `chunk_index`     | `number`        | Chunk position within the page         |
| `content_sha256`  | `string`        | Change detection hash                  |
| `updated_at`      | `string` (ISO)  | Last write timestamp                   |

Sync metadata collection `rag_sync_state` (document id = `sha256(url)`):

| Field                  | Type            | Notes                                    |
| ---------------------- | --------------- | ---------------------------------------- |
| `url`                  | `string`        | Source documentation URL                 |
| `sitemap_lastmod`      | `string`        | Last seen sitemap `lastmod`              |
| `content_hash`         | `string`        | SHA-256 of the cleaned page Markdown     |
| `chunk_hashes`         | `string[]`      | Per-chunk SHA-256 hashes                 |
| `chunk_doc_ids`        | `string[]`      | Firestore chunk document ids             |
| `last_checked_at`      | `string` (ISO)  | Last successful check                    |
| `last_indexed_at`      | `string` (ISO)  | Last successful index                    |
| `embedding_model`      | `string`        | Model that produced the page's vectors   |
| `consecutive_failures` | `number`        | Consecutive fetch/index failures         |

Sitemap cache collection `rag_sitemap_cache` (document id = `sha256(child_sitemap_url)`):
`url`, `lastmod`, `scope_signature`, `etag`, `http_last_modified`, `fetched_at`
and `entries` (in-scope `{loc, lastmod}` pairs). Health snapshot collection
`rag_sync_status` stores the latest run under document `current`.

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

## Security model

No BYOK (bring-your-own-key) system remains. Chat inference and embeddings are
served by the backend's Cloudflare Workers AI credentials only; end users never
supply an LLM API key.

| Flow                                  | Behavior                                                  |
| ------------------------------------- | --------------------------------------------------------- |
| Sign up                               | Account created **unverified**; verification email sent   |
| Login (unverified)                    | `403 EMAIL_NOT_VERIFIED`                                  |
| Verify email (single-use token)       | Token consumed; account marked verified                   |
| Resend verification                   | Rate-limited (60 s cooldown); does not reveal existence   |
| Chat (verified, free tier)            | Server Workers AI credentials; 20 queries/day per browser id |
| Chat (unverified / unauthenticated)   | `403 EMAIL_NOT_VERIFIED` / `401 Authentication required`  |
| Admin notification                    | Non-sensitive metadata to `ADMIN_NOTIFY_EMAIL` on signup  |

Secrets (`CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`,
`SMTP_APP_PASSWORD`, `JWT_SECRET_KEY`, `QUOTA_HASH_PEPPER`,
`FIREBASE_CREDENTIALS_JSON`) are never committed and never logged or emailed.
Raw IPs and browser ids are never persisted — only salted hashes.

## Local setup

### Backend

```bash
cd backend
python -m venv .venv && source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp ../.env.example .env  # fill in CLOUDFLARE_ACCOUNT_ID/API_TOKEN, GOOGLE_CLIENT_ID, SMTP + Firebase credentials
uvicorn main:app --reload --port 8000
```

Health check: `curl http://localhost:8000/health`

Email verification and admin notifications require `SMTP_HOST`, `SMTP_PORT`,
`SMTP_USER`, `SMTP_APP_PASSWORD`, `SMTP_FROM` and `ADMIN_NOTIFY_EMAIL`. For local
development without a working SMTP, signup still completes — email dispatch
failures are logged and never crash the request.

### Frontend

```bash
cd frontend
npm install
cp ../.env.example .env.local  # set NEXT_PUBLIC_API_URL=http://localhost:8000 and NEXT_PUBLIC_GOOGLE_CLIENT_ID
npm run dev
```

Open http://localhost:3000. Sign up, then click the verification link in your
inbox (or use the "Resend verification email" action) before chatting. If
`NEXT_PUBLIC_GOOGLE_CLIENT_ID` is set, a "Continue with Google" button appears
on Log In and Sign Up.

### Docker (backend)

```bash
docker build -t gcp-live-rag-agent ./backend
docker run --rm -p 8000:8000 --env-file .env gcp-live-rag-agent
```

### Initial knowledge base load

```bash
cd backend
CLOUDFLARE_ACCOUNT_ID=... CLOUDFLARE_API_TOKEN=... \
  FIREBASE_CREDENTIALS_JSON=... MAX_CORPUS_URLS=500 MAX_PAGES=200 \
  MAX_EMBEDDINGS_PER_RUN=750 python ingestion/update_docs.py
```

The first backfill is resumable: if the embedding budget or daily Workers AI
allocation is reached mid-run, already-embedded chunks are kept and the next
run continues with never-indexed URLs first. `MAX_CORPUS_URLS`, `MAX_PAGES`
and `MAX_EMBEDDINGS_PER_RUN` can be overridden when triggering the workflow
manually.

> **Switching from Gemini vectors:** EmbeddingGemma 2 vectors are not
> compatible with `gemini-embedding-001` vectors, even at the same 768
> dimensions. Clear `gcloud_docs` and `rag_sync_state` once before the first
> Cloudflare-backed sync so the corpus is re-indexed with the new model.

## Deployment

### Backend → Render

1. Create a new **Web Service** from this repository.
2. Root directory `backend`, runtime **Docker** (uses `backend/Dockerfile`).
3. Environment variables (set in the Render dashboard — see `render.yaml`):
   `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`,
   `CLOUDFLARE_CHAT_MODEL=@cf/openai/gpt-oss-20b`,
   `CLOUDFLARE_CHAT_MAX_TOKENS=1024`,
   `FIREBASE_CREDENTIALS_JSON`,
   `JWT_SECRET_KEY`, `QUOTA_HASH_PEPPER`, `GOOGLE_CLIENT_ID`,
   `ALLOWED_ORIGINS=https://frontend-cyan-two-33.vercel.app`,
   `FRONTEND_URL=https://frontend-cyan-two-33.vercel.app`,
   `SMTP_USER`, `SMTP_APP_PASSWORD`, `SMTP_FROM`, `ADMIN_NOTIFY_EMAIL`.
4. Deploy. The free tier sleeps after inactivity — the frontend pings
   `/health` on load to wake it and shows a "Waking up server..." indicator.

### Frontend → Vercel

1. Import the repository into Vercel, root directory `frontend`.
2. Framework preset **Next.js** (defaults are used).
3. Environment variables: `NEXT_PUBLIC_API_URL=https://gcp-live-rag-backend.onrender.com`
   and `NEXT_PUBLIC_GOOGLE_CLIENT_ID` (from the Google Cloud Console; enables the
   "Continue with Google" button).
4. Deploy.

### CI / GitHub Actions

The [`ci.yml`](.github/workflows/ci.yml) workflow runs `pytest` against the
backend on every commit and push (starts MongoDB via `docker-compose`, lints,
then runs the test suite).

Add repository secrets `FIREBASE_CREDENTIALS_JSON`,
`CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` for the
[`sync_docs.yml`](.github/workflows/sync_docs.yml) knowledge-base refresh
(runs daily at 03:17 UTC and on demand, writing sync metrics and health
warnings to the GitHub step summary).

## API reference

| Method | Path                        | Description                                                       |
| ------ | --------------------------- | ----------------------------------------------------------------- |
| `GET`  | `/health`                   | Readiness probe: MongoDB + quota status                           |
| `GET`  | `/quota`                    | Remaining free daily quota for `x-client-id`                      |
| `POST` | `/auth/signup`              | Register (unverified); sends verification email                   |
| `POST` | `/auth/login`               | `403 EMAIL_NOT_VERIFIED` if not verified; `401` for Google-only (password-less) accounts |
| `POST` | `/auth/google`              | Sign in / link with a Google ID token (`{ "credential": "..." }`); returns JWT or `503 GOOGLE_AUTH_NOT_CONFIGURED` |
| `GET`  | `/auth/verify?token=...`    | Single-use, time-limited email verification                       |
| `POST` | `/auth/resend-verification` | Resend verification email (rate limited)                          |
| `GET`  | `/auth/me`                  | Current user (`email_verified` flag)                              |
| `GET`  | `/activity`                 | Current user's activity log (authenticated)                       |
| `POST` | `/chat`                     | Workers AI completion (verified users only); `{reply, mode, model, ...}`|

## Tech stack

- **LLM (chat)**: [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/) `@cf/openai/gpt-oss-20b` (`CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`)
- **Embeddings (RAG only)**: [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/models/embeddinggemma-2/) `@cf/google/embeddinggemma-2` (`CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`)
- **Retrieval**: Firebase Firestore Vector Search (`find_nearest`, COSINE)
- **Database**: MongoDB (users, quotas, verification tokens, activity)
- **Email**: Google Workspace SMTP (`smtp.gmail.com:587` STARTTLS)
- **Backend**: FastAPI 0.168.3 + Uvicorn 0.58.0 (Python 3.11)
- **Frontend**: Next.js 16.5.3 (App Router) + React 19.3.1 + Tailwind CSS v4 + TypeScript 7.1.2
- **Ingestion**: curated sitemap crawler (Firestore sitemap cache) + Workers AI `@cf/google/embeddinggemma-2`
- **CI/CD**: GitHub Actions, Render, Vercel

### Dependency notes

- `httpx` is intentionally pinned to `0.28.1` (`backend/requirements-dev.txt`): `firebase-admin==7.8.0` transitively requires `httpx==0.28.1`, and bumping `httpx` to `0.29.0` causes a pip `ResolutionImpossible` conflict. Do not upgrade `httpx` until `firebase-admin` relaxes its pin.

## License

MIT
