"""FastAPI entrypoint for the GCP & Kubernetes Live RAG Agent.

Endpoints:
    GET  /health  - readiness probe used by the frontend to wake the server
    POST /chat    - run the Google ADK agent (BYOK or Free Tier mode)
    POST /auth/signup  - register a new user
    POST /auth/login   - log in
    GET  /auth/me      - get current user info
"""

from __future__ import annotations

import asyncio
import bcrypt
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types as genai_types
from pydantic import BaseModel, Field

from agent.rag_tool import make_rag_tool

from activity import get_user_activity, hash_client_ip, log_activity
from config import settings
from mongo import ensure_indexes, mongo_state
from quota import QuotaDecision, QuotaService
from security import (
    SecurityMiddleware,
    IdentityService,
    InMemoryBurstLimiter,
    USERS_COLLECTION,
    create_access_token,
    decode_access_token,
    extract_bearer_token,
    get_client_ip,
    hash_password,
    parse_bool_header,
    redact_secrets,
    seconds_until_utc_midnight,
    validate_api_key,
    validate_client_id,
    verify_password,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
logger = logging.getLogger("gcp-live-rag-agent")

APP_NAME = "gcp_live_rag_agent"

# New AI Studio keys are not served the pinned gemini-2.5-* models; the
# "-latest" aliases always resolve to a served generation.
ALLOWED_BYOK_MODELS = ("gemini-flash-latest", "gemini-pro-latest")
DEFAULT_BYOK_MODEL = "gemini-flash-latest"
FREE_TIER_MODEL = "gemini-flash-lite-latest"

AGENT_INSTRUCTION = """
You are the GCP & Kubernetes Live RAG Assistant, an expert Google Cloud and
Kubernetes consultant for developers and DevOps engineers.

Hard rules:
1. ALWAYS call the `search_gcp_documentation` tool FIRST, before writing any
   part of your answer. Never answer a technical question from memory alone.
   Formulate one focused query containing the product name, error code or CLI
   flag (e.g. "GKE workload identity 403", "gcloud run deploy yaml").
2. Base your answer on the tool results. If the documentation excerpts do not
   cover the question, say so explicitly and clearly mark anything that comes
   from general knowledge.
3. Present every command (gcloud, kubectl, docker), YAML manifest and
   Dockerfile inside clean fenced Markdown code blocks with the correct
   language tag (```bash, ```yaml, ```dockerfile, ```json).
4. Keep answers concise and actionable: explain the why in one short
   paragraph, then show the exact commands or configuration to run.
5. NEVER invent CLI flags, API fields or Kubernetes resources that are not in
   the sources. NEVER ask for or expose credentials, project ids or keys.
6. End every answer with a "## Sources" section listing the official
   documentation URLs returned by the tool as a Markdown list. If the tool
   returned no results, write "## Sources" with a note that no documentation
   excerpt was found.
"""

app = FastAPI(
    title="GCP & Kubernetes Live RAG Agent",
    description="Google ADK agent with live Firestore Vector Search over the official GCP docs.",
    version="1.0.0",
    lifespan=lifespan,
)

oauth2_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(oauth2_scheme),
) -> Optional[dict]:
    """Decode the bearer JWT and return the current user, or ``None`` if unauthenticated."""
    if not credentials:
        return None
    token = credentials.credentials
    try:
        payload = decode_access_token(token, settings=settings)
        return {"user_id": payload["sub"], "email": payload["email"]}
    except Exception:  # noqa: BLE001 - invalid/expired token -> unauthenticated
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # On startup: connect to MongoDB, ensure indexes
    connected = await mongo_state.connect()
    if connected:
        logger.info("MongoDB connected")
        await ensure_indexes()
    else:
        logger.warning("Starting without MongoDB")
    
    yield
    
    # On shutdown: close MongoDB connection
    await mongo_state.close()

app.add_middleware(
    CORSMiddleware,
    # ALLOWED_ORIGINS is the canonical setting; CORS_ORIGINS kept as a legacy
    # alias. Defaults include the local Next.js dev server.
    allow_origins=[
        origin.strip()
        for origin in (
            os.getenv("ALLOWED_ORIGINS") or os.getenv("CORS_ORIGINS") or "*"
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    model: Optional[str] = Field(default=None, description="BYOK model id: gemini-flash-latest or gemini-pro-latest")


class ChatResponse(BaseModel):
    reply: str
    mode: str  # "byok" or "free"
    model: str
    remaining_free_queries: Optional[int] = None


class SignupRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class MeResponse(BaseModel):
    user_id: str
    email: str


# The ADK Runner reads the Gemini key from GOOGLE_API_KEY, which is process
# wide: agent runs are serialized so BYOK and free-tier keys never interleave.
_agent_lock = asyncio.Lock()
_session_service = InMemorySessionService()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "message": "Agent service is ready"}


async def _run_agent(message: str, api_key: str, model_id: str) -> str:
    """Create a single-shot ADK agent and collect its final answer."""
    os.environ["GOOGLE_API_KEY"] = api_key

    agent = LlmAgent(
        name="gcp_rag_agent",
        model=model_id,
        description="Answers Google Cloud and Kubernetes questions using live official documentation.",
        instruction=AGENT_INSTRUCTION,
        tools=[make_rag_tool(api_key)],
    )
    runner = Runner(app_name=APP_NAME, agent=agent, session_service=_session_service)

    session = await _session_service.create_session(app_name=APP_NAME, user_id="web-user")
    content = genai_types.Content(role="user", parts=[genai_types.Part(text=message)])

    final_text = ""
    try:
        async for event in runner.run_async(
            user_id="web-user", session_id=session.id, new_message=content
        ):
            if event.is_final_response() and event.content and event.content.parts:
                text = "".join(
                    part.text or "" for part in event.content.parts if part.text
                )
                if text.strip():
                    final_text = text.strip()
    finally:
        try:
            await _session_service.delete_session(
                app_name=APP_NAME, user_id="web-user", session_id=session.id
            )
        except Exception:  # noqa: BLE001 - session cleanup must never fail the request
            pass

    if not final_text:
        raise RuntimeError("The agent returned an empty response. Please try again.")
    return final_text


@app.post("/auth/signup", response_model=AuthResponse)
async def signup(payload: SignupRequest, request: Request) -> AuthResponse:
    """Register a new user with email + password."""
    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    ip_hash = hash_client_ip(_client_ip(request), settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    existing = await db[USERS_COLLECTION].find_one({"email": payload.email})
    if existing:
        await log_activity(
            mongo_state.get_db,
            action="signup_failed",
            email=payload.email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={"reason": "user_already_exists"},
        )
        raise HTTPException(status_code=400, detail="User already exists")

    password_hash = hash_password(payload.password)
    result = await db[USERS_COLLECTION].insert_one(
        {
            "email": payload.email,
            "password_hash": password_hash,
            "created_at": datetime.now(timezone.utc),
        }
    )

    user_id = str(result.inserted_id)
    await log_activity(
        mongo_state.get_db,
        action="signup",
        user_id=user_id,
        email=payload.email,
        ip_hash=ip_hash,
        user_agent=user_agent,
    )

    token = create_access_token(
        data={"sub": user_id, "email": payload.email},
        settings=settings,
    )
    return AuthResponse(access_token=token, token_type="bearer")


@app.post("/auth/login", response_model=AuthResponse)
async def login(payload: LoginRequest, request: Request) -> AuthResponse:
    """Log in with email + password and return a JWT access token."""
    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    ip_hash = hash_client_ip(_client_ip(request), settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    doc = await db[USERS_COLLECTION].find_one({"email": payload.email})
    if doc is None or not verify_password(payload.password, doc["password_hash"]):
        await log_activity(
            mongo_state.get_db,
            action="login_failed",
            user_id=str(doc["_id"]) if doc is not None else None,
            email=payload.email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={"reason": "invalid_credentials"},
        )
        raise HTTPException(status_code=400, detail="Invalid credentials")

    user_id = str(doc["_id"])
    await log_activity(
        mongo_state.get_db,
        action="login",
        user_id=user_id,
        email=doc["email"],
        ip_hash=ip_hash,
        user_agent=user_agent,
    )

    token = create_access_token(
        data={"sub": user_id, "email": doc["email"]},
        settings=settings,
    )
    return AuthResponse(access_token=token, token_type="bearer")


@app.get("/auth/me", response_model=MeResponse)
async def me(
    current_user: Optional[dict] = Depends(get_current_user),
) -> MeResponse:
    """Return the current authenticated user's info."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return MeResponse(user_id=current_user["user_id"], email=current_user["email"])


@app.get("/activity")
async def activity(
    limit: int = 50,
    current_user: Optional[dict] = Depends(get_current_user),
) -> dict[str, Any]:
    """Return recent MongoDB activity logs for the authenticated user."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    items = await get_user_activity(
        mongo_state.get_db,
        user_id=current_user["user_id"],
        limit=limit,
    )
    return {"items": items}


@app.post("/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    current_user: Optional[dict] = Depends(get_current_user),
    x_gemini_api_key: Optional[str] = Header(default=None, alias="x-gemini-api-key"),
) -> ChatResponse:
    client_ip = _client_ip(request)
    ip_hash = hash_client_ip(client_ip, settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    if not current_user:
        await log_activity(
            mongo_state.get_db,
            action="chat_unauthenticated",
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={"question_length": len(payload.message)},
        )
        raise HTTPException(status_code=401, detail="Authentication required")

    user_id = current_user["user_id"]
    user_email = current_user.get("email")
    user_key = (x_gemini_api_key or "").strip()
    started_at = time.monotonic()

    if user_key:
        # BYOK mode: no quota, user's own key and model choice.
        model_id = payload.model if payload.model in ALLOWED_BYOK_MODELS else DEFAULT_BYOK_MODEL
        api_key = user_key
        mode = "byok"
        remaining = None

        try:
            async with _agent_lock:
                reply = await _run_agent(payload.message, api_key, model_id)
        except HTTPException as error:
            await log_activity(
                mongo_state.get_db,
                action="chat",
                user_id=user_id,
                email=user_email,
                ip_hash=ip_hash,
                user_agent=user_agent,
                details={
                    "mode": mode,
                    "model": model_id,
                    "question": payload.message,
                    "status": "error",
                    "error": error.detail,
                    "latency_ms": int((time.monotonic() - started_at) * 1000),
                },
            )
            raise
        except Exception as error:  # noqa: BLE001 - normalize upstream failures
            logger.warning("Agent run failed: %s", error)
            await log_activity(
                mongo_state.get_db,
                action="chat",
                user_id=user_id,
                email=user_email,
                ip_hash=ip_hash,
                user_agent=user_agent,
                details={
                    "mode": mode,
                    "model": model_id,
                    "question": payload.message,
                    "status": "error",
                    "error": str(error),
                    "latency_ms": int((time.monotonic() - started_at) * 1000),
                },
            )
            raise HTTPException(
                status_code=502,
                detail=f"Agent request failed: {error}",
            ) from error

        await log_activity(
            mongo_state.get_db,
            action="chat",
            user_id=user_id,
            email=user_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={
                "mode": mode,
                "model": model_id,
                "question": payload.message,
                "status": "success",
                "reply_length": len(reply),
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
        return ChatResponse(
            reply=reply,
            mode=mode,
            model=model_id,
            remaining_free_queries=remaining,
        )

    # Free tier mode: server demo key, economic model, per-user daily quota.
    server_key = os.getenv("SERVER_DEMO_API_KEY", "").strip()
    if not server_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Free tier is temporarily unavailable because no server demo "
                "key is configured. Please use your own Gemini API key."
            ),
        )

    # Resolve the authenticated user's identity for quota tracking.
    try:
        identity_service = IdentityService(lambda: mongo_state.get_db(), settings)
        pepper = await identity_service.pepper()
        identity = identity_service.resolve(
            None,
            client_ip,
            pepper,
            user_id=user_id,
            user_email=user_email,
        )
    except RuntimeError as error:
        # MongoDB is down and no QUOTA_HASH_PEPPER env var is configured.
        raise HTTPException(status_code=503, detail=str(error)) from error

    quota_service = QuotaService(mongo_state, settings)
    decision = await quota_service.reserve(identity)
    if not decision.allowed:
        await log_activity(
            mongo_state.get_db,
            action="chat",
            user_id=user_id,
            email=user_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={
                "mode": "free",
                "model": FREE_TIER_MODEL,
                "question": payload.message,
                "status": "quota_exceeded",
            },
        )
        raise HTTPException(
            status_code=429,
            detail=decision.detail or "Daily free quota exceeded.",
        )

    try:
        async with _agent_lock:
            reply = await _run_agent(payload.message, server_key, FREE_TIER_MODEL)
    except HTTPException as error:
        await quota_service.refund(decision)
        await log_activity(
            mongo_state.get_db,
            action="chat",
            user_id=user_id,
            email=user_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={
                "mode": "free",
                "model": FREE_TIER_MODEL,
                "question": payload.message,
                "status": "error",
                "error": error.detail,
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
        raise
    except Exception as error:  # noqa: BLE001 - normalize upstream failures
        await quota_service.refund(decision)
        logger.warning("Agent run failed: %s", error)
        await log_activity(
            mongo_state.get_db,
            action="chat",
            user_id=user_id,
            email=user_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={
                "mode": "free",
                "model": FREE_TIER_MODEL,
                "question": payload.message,
                "status": "error",
                "error": str(error),
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
        raise HTTPException(
            status_code=502,
            detail=f"Agent request failed: {error}",
        ) from error

    await log_activity(
        mongo_state.get_db,
        action="chat",
        user_id=user_id,
        email=user_email,
        ip_hash=ip_hash,
        user_agent=user_agent,
        details={
            "mode": "free",
            "model": FREE_TIER_MODEL,
            "question": payload.message,
            "status": "success",
            "remaining_free_queries": decision.remaining,
            "reply_length": len(reply),
            "latency_ms": int((time.monotonic() - started_at) * 1000),
        },
    )
    return ChatResponse(
        reply=reply,
        mode="free",
        model=FREE_TIER_MODEL,
        remaining_free_queries=decision.remaining,
    )
