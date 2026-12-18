"""FastAPI entrypoint for the GCP & Kubernetes Live RAG Agent.

Endpoints:
    GET  /health            - readiness probe used by the frontend to wake the server
    GET  /quota             - remaining free daily quota for an anonymous client id
    POST /auth/signup       - register a new user (unverified by default)
    POST /auth/login        - log in; 403 EMAIL_NOT_VERIFIED if unverified
    GET  /auth/verify       - verify email with a single-use token
    POST /auth/resend-verification - resend verification email (rate limited)
    GET  /auth/me           - get current user info
    GET  /activity          - current user's activity log (authenticated)
    POST /chat              - Cloudflare Workers AI completion (free tier, server key), verified users only

Architecture notes:
    * Chat/completion inference is provided by Cloudflare Workers AI
      (``@cf/openai/gpt-oss-20b`` via CLOUDFLARE_ACCOUNT_ID +
      CLOUDFLARE_API_TOKEN). Google ADK / Gemini chat is fully removed and
      there is no BYOK (bring-your-own-key) system.
    * The RAG embedding path (@cf/google/embeddinggemma-2 via Cloudflare
      Workers AI / CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN) lives
      exclusively in ``backend/agent/rag_tool.py`` and is never invoked from
      this module, so no active embedding call exists outside the isolated path.
    * Email verification is mandatory: accounts are created unverified and
      /chat returns 403 EMAIL_NOT_VERIFIED until the address is verified.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import requests
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.oauth2 import id_token
from pydantic import BaseModel, Field

from activity import get_user_activity, hash_client_ip, log_activity
from chat_llm import (
    DEFAULT_CLOUDFLARE_CHAT_MODEL,
    CloudflareChatError,
    request_chat_completion,
)
from config import settings
from mailer import send_admin_notification, send_verification_email
from mongo import ensure_indexes, mongo_state
from quota import QuotaService
from security import (
    USERS_COLLECTION,
    IdentityService,
    InMemoryBurstLimiter,
    SecurityMiddleware,
    create_access_token,
    decode_access_token,
    get_client_ip,
    hash_password,
    redact_secrets,
    validate_client_id,
    verify_password,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
logger = logging.getLogger("gcp-live-rag-agent")

APP_NAME = "gcp_live_rag_agent"

# ---------------------------------------------------------------------------
# Cloudflare Workers AI (chat/completion, server-managed free tier)
# ---------------------------------------------------------------------------

DEFAULT_CHAT_MODEL = settings.cloudflare_chat_model or DEFAULT_CLOUDFLARE_CHAT_MODEL
CLOUDFLARE_CHAT_MODEL = DEFAULT_CHAT_MODEL
CLOUDFLARE_CHAT_MAX_TOKENS = settings.cloudflare_chat_max_tokens

# System instruction for the Cloudflare Workers AI assistant.
SYSTEM_INSTRUCTION = """\
You are the GCP & Kubernetes Live RAG Assistant, an expert Google Cloud and
Kubernetes consultant for developers and DevOps engineers.

Hard rules:
1. Base your answer on reliable knowledge of Google Cloud and Kubernetes.
   Never invent CLI flags, API fields, or Kubernetes resources.
2. Present every command (gcloud, kubectl, docker), YAML manifest and
   Dockerfile inside clean fenced Markdown code blocks with the correct
   language tag (```bash, ```yaml, ```dockerfile, ```json).
3. Keep answers concise and actionable: explain the why in one short
   paragraph, then show the exact commands or configuration to run.
4. NEVER ask for or expose credentials, project ids, or API keys.
5. End every answer with a "## Sources" section listing the official
   documentation URLs you relied on as a Markdown list.
"""


async def _run_agent(message: str, api_token: str, model_id: str) -> str:
    """Run a Cloudflare Workers AI chat completion in a worker thread.

    The HTTP call is synchronous, so it runs in a worker thread to avoid
    blocking the event loop. This function is a stable monkeypatch target for
    the test suite (``main._run_agent``).
    """
    account_id = (os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if not account_id or not api_token:
        raise CloudflareChatError(
            "Cloudflare credentials missing (set CLOUDFLARE_ACCOUNT_ID and "
            "CLOUDFLARE_API_TOKEN)."
        )

    def _sync_call() -> str:
        return request_chat_completion(
            [
                {"role": "system", "content": SYSTEM_INSTRUCTION},
                {"role": "user", "content": message},
            ],
            account_id=account_id,
            api_token=api_token,
            model=model_id or CLOUDFLARE_CHAT_MODEL,
            max_tokens=CLOUDFLARE_CHAT_MAX_TOKENS,
        )

    text = await asyncio.to_thread(_sync_call)
    if not text:
        raise RuntimeError("The agent returned an empty response. Please try again.")
    return text


# ---------------------------------------------------------------------------
# App & auth helpers
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    connected = await mongo_state.connect()
    if connected:
        logger.info("MongoDB connected")
        await ensure_indexes()
    else:
        logger.warning("Starting without MongoDB")

    yield

    await mongo_state.close()


app = FastAPI(
    title="GCP & Kubernetes Live RAG Agent",
    description="Cloudflare Workers AI agent with live Firestore Vector Search over the official GCP docs.",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None if not settings.enable_api_docs else "/docs",
    redoc_url=None if not settings.enable_api_docs else "/redoc",
    openapi_url=None if not settings.enable_api_docs else "/openapi.json",
)

app.add_middleware(SecurityMiddleware, settings=settings)

# Per-process burst limiter for auth endpoints (applies to POST /auth/google).
app.state.auth_burst = InMemoryBurstLimiter()

app.add_middleware(
    CORSMiddleware,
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

oauth2_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(oauth2_scheme),  # noqa: B008
) -> dict | None:
    if not credentials:
        return None
    token = credentials.credentials
    try:
        payload = decode_access_token(token, settings=settings)
        return {
            "user_id": payload["sub"],
            "email": payload["email"],
            "email_verified": bool(payload.get("email_verified")),
        }
    except Exception:  # noqa: BLE001
        return None


async def require_verified_user(
    current_user: dict | None = Depends(get_current_user),  # noqa: B008
) -> dict:
    """Return current user only if authenticated AND email-verified.

    Unauthenticated -> 401. Authenticated but unverified -> 403 EMAIL_NOT_VERIFIED.
    """
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not current_user.get("email_verified"):
        raise HTTPException(status_code=403, detail="EMAIL_NOT_VERIFIED")
    return current_user


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)


class ChatResponse(BaseModel):
    reply: str
    mode: str = "free"
    model: str
    remaining_free_queries: int | None = None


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
    email_verified: bool


class VerifyRequest(BaseModel):
    token: str


class ResendVerificationRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=255)


class GoogleLoginRequest(BaseModel):
    credential: str = Field(..., min_length=1, description="Google ID token (credential) from Google Sign-In.")


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------


def _frontend_url() -> str:
    return os.getenv("FRONTEND_URL", "http://localhost:3000").strip()


def _hash_verification_token(token: str) -> str:
    """Fast SHA-256 hash for high-entropy UUID verification tokens.

    Verification tokens are uuid.uuid4().hex (128 bits of entropy), so SHA-256
    is more than sufficient and avoids the ~100ms bcrypt cost per verification.
    A bcrypt fallback is kept in verify_email for tokens hashed by older code.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@app.post("/auth/signup", response_model=AuthResponse)
async def signup(
    payload: SignupRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> AuthResponse:
    """Register a new user. The account is created unverified and a
    verification email is sent. Login is blocked until verification.

    Email dispatch is moved to BackgroundTasks so the HTTP response returns
    immediately instead of waiting on SMTP/Resend I/O (which can block on
    Render's free tier and surface as 502/CORS errors in the browser).
    """
    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    normalized_email = payload.email.strip().lower()
    ip = get_client_ip(request, settings)
    ip_hash = hash_client_ip(ip, settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    existing = await db[USERS_COLLECTION].find_one({"email": normalized_email})
    if existing:
        if not existing.get("email_verified", False):
            # Existing unverified account: guide the frontend to the verify/resend
            # flow instead of returning a generic 400 "user already exists".
            raise HTTPException(status_code=403, detail="EMAIL_NOT_VERIFIED")
        await log_activity(
            mongo_state.get_db,
            action="signup_failed",
            email=normalized_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={"reason": "user_already_exists"},
        )
        raise HTTPException(status_code=400, detail="User already exists")

    # Hash password off the event loop (bcrypt is CPU-bound).
    password_hash = await asyncio.to_thread(hash_password, payload.password)
    now = datetime.now(UTC)

    # Generate a single-use, time-limited verification token (stored hashed).
    token = uuid.uuid4().hex
    token_hash = _hash_verification_token(token)
    expires_at = now + timedelta(seconds=settings.verification_token_ttl_seconds)

    result = await db[USERS_COLLECTION].insert_one(
        {
            "email": normalized_email,
            "password_hash": password_hash,
            "email_verified": False,
            "verification_token_hash": token_hash,
            "verification_token_expires_at": expires_at,
            "created_at": now,
        }
    )

    user_id = str(result.inserted_id)
    await log_activity(
        mongo_state.get_db,
        action="signup",
        user_id=user_id,
        email=normalized_email,
        ip_hash=ip_hash,
        user_agent=user_agent,
    )

    # Dispatch emails in the background so the response is not delayed.
    background_tasks.add_task(
        _dispatch_signup_emails, normalized_email, token, user_id, now
    )

    token_jwt = create_access_token(
        data={"sub": user_id, "email": normalized_email, "email_verified": False},
        settings=settings,
    )
    return AuthResponse(access_token=token_jwt, token_type="bearer")


def _dispatch_signup_emails(email: str, token: str, user_id: str, created_at: datetime) -> None:
    """Send verification email and admin notification in the background.

    Runs after the HTTP response is returned; failures are logged cleanly and
    never crash the signup flow.
    """
    try:
        send_verification_email(
            to_email=email,
            verification_token=token,
            frontend_url=_frontend_url(),
            settings=settings,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Verification email dispatch failed: %s", redact_secrets(str(error)))

    try:
        send_admin_notification(
            new_user_email=email,
            user_id=user_id,
            created_at=created_at,
            settings=settings,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Admin notification dispatch failed: %s", redact_secrets(str(error)))


@app.post("/auth/login", response_model=AuthResponse)
async def login(payload: LoginRequest, request: Request) -> AuthResponse:
    """Log in with email + password. Blocked with 403 EMAIL_NOT_VERIFIED if the
    account has not been verified."""
    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    ip = get_client_ip(request, settings)
    ip_hash = hash_client_ip(ip, settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    doc = await db[USERS_COLLECTION].find_one({"email": payload.email.strip().lower()})
    password_hash = doc.get("password_hash") if doc else None
    # A Google-only account has ``password_hash=None``. Password login for such
    # accounts must be rejected generically (401) without calling bcrypt on
    # None (which would raise TypeError / 500).
    if doc is None or not password_hash or not verify_password(payload.password, password_hash):
        await log_activity(
            mongo_state.get_db,
            action="login_failed",
            user_id=str(doc["_id"]) if doc is not None else None,
            email=payload.email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={"reason": "invalid_credentials"},
        )
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not doc.get("email_verified", False):
        await log_activity(
            mongo_state.get_db,
            action="login_blocked_unverified",
            user_id=str(doc["_id"]),
            email=doc["email"],
            ip_hash=ip_hash,
            user_agent=user_agent,
        )
        raise HTTPException(status_code=403, detail="EMAIL_NOT_VERIFIED")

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
        data={
            "sub": user_id,
            "email": doc["email"],
            "email_verified": bool(doc.get("email_verified", False)),
        },
        settings=settings,
    )
    return AuthResponse(access_token=token, token_type="bearer")


@app.post("/auth/google", response_model=AuthResponse)
async def google_login(
    payload: GoogleLoginRequest,
    request: Request,
) -> AuthResponse:
    """Sign in or link an account using a Google ID token (Google Sign-In).

    Verifies the ID token with ``google.oauth2.id_token.verify_oauth2_token``,
    then:
      1. logs in an existing account linked by ``google_sub``;
      2. links ``google_sub`` to an existing email/password account;
      3. creates a new Google-only account (verified, no password, no
         verification email).

    Returns ``503 GOOGLE_AUTH_NOT_CONFIGURED`` when ``GOOGLE_CLIENT_ID`` is
    unset.
    """
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="GOOGLE_AUTH_NOT_CONFIGURED")

    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    ip = get_client_ip(request, settings)
    ip_hash = hash_client_ip(ip, settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    # Auth rate limit (per client IP) to protect the ID-token verification path.
    auth_burst = getattr(request.app.state, "auth_burst", None)
    if auth_burst is not None:
        allowed, retry_after = await auth_burst.allow(
            f"auth:google:{ip_hash}",
            settings.chat_burst_limit,
            settings.chat_burst_window_seconds,
        )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="RATE_LIMITED",
                headers={"Retry-After": str(retry_after)},
            )

    # Verify the Google ID token (audience = GOOGLE_CLIENT_ID).
    try:
        idinfo = id_token.verify_oauth2_token(
            payload.credential, requests.Request(), settings.google_client_id
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Google ID token verification failed: %s", redact_secrets(str(error)))
        raise HTTPException(status_code=401, detail="Invalid Google credential")

    if idinfo.get("iss") not in {"accounts.google.com", "https://accounts.google.com"}:
        raise HTTPException(status_code=401, detail="Invalid Google credential")

    if idinfo.get("email_verified") is not True:
        raise HTTPException(status_code=403, detail="GOOGLE_EMAIL_NOT_VERIFIED")

    google_sub = str(idinfo["sub"])
    email = (idinfo.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Invalid Google credential")

    now = datetime.now(UTC)

    def _issue_token(user_id: str, user_email: str) -> AuthResponse:
        token = create_access_token(
            data={"sub": user_id, "email": user_email, "email_verified": True},
            settings=settings,
        )
        return AuthResponse(access_token=token, token_type="bearer")

    # 1. Existing Google-linked account: log in (ensure email_verified=True).
    user = await db[USERS_COLLECTION].find_one({"google_sub": google_sub})
    if user is not None:
        if not user.get("email_verified", False):
            await db[USERS_COLLECTION].update_one(
                {"_id": user["_id"]}, {"$set": {"email_verified": True}}
            )
        user_email = user.get("email") or email
        await log_activity(
            mongo_state.get_db,
            action="google_login",
            user_id=str(user["_id"]),
            email=user_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
        )
        return _issue_token(str(user["_id"]), user_email)

    # 2. Existing email/password account: link google_sub, mark verified,
    #    clear pending verification tokens, keep password_hash.
    user = await db[USERS_COLLECTION].find_one({"email": email})
    if user is not None:
        await db[USERS_COLLECTION].update_one(
            {"_id": user["_id"]},
            {
                "$set": {"google_sub": google_sub, "email_verified": True},
                "$unset": {
                    "verification_token_hash": "",
                    "verification_token_expires_at": "",
                    "verification_last_sent_at": "",
                },
            },
        )
        user_email = user.get("email") or email
        await log_activity(
            mongo_state.get_db,
            action="google_linked",
            user_id=str(user["_id"]),
            email=user_email,
            ip_hash=ip_hash,
            user_agent=user_agent,
            details={
                "provider": "google",
                "password_hash_kept": bool(user.get("password_hash")),
            },
        )
        return _issue_token(str(user["_id"]), user_email)

    # 3. New Google-only user: verified, no password, no verification email.
    result = await db[USERS_COLLECTION].insert_one(
        {
            "email": email,
            "google_sub": google_sub,
            "auth_provider": "google",
            "password_hash": None,
            "email_verified": True,
            "created_at": now,
        }
    )
    user_id = str(result.inserted_id)

    # Masked admin notification: SMTP errors must never break the login flow.
    try:
        send_admin_notification(
            new_user_email=email,
            user_id=user_id,
            created_at=now,
            settings=settings,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Google signup admin notification failed: %s", redact_secrets(str(error)))

    await log_activity(
        mongo_state.get_db,
        action="google_signup",
        user_id=user_id,
        email=email,
        ip_hash=ip_hash,
        user_agent=user_agent,
    )

    return _issue_token(user_id, email)


@app.get("/auth/verify")
async def verify_email(token: str, request: Request) -> dict:
    """Verify an email address using a single-use, time-limited token."""
    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    ip = get_client_ip(request, settings)
    ip_hash = hash_client_ip(ip, settings.jwt_secret_key)

    now = datetime.now(UTC)

    # 1. Fast O(1) SHA-256 lookup (tokens hashed by current code).
    sha_hash = _hash_verification_token(token)
    candidate = await db[USERS_COLLECTION].find_one(
        {
            "email_verified": False,
            "verification_token_hash": sha_hash,
            "verification_token_expires_at": {"$gt": now},
        }
    )

    # 2. Backward-compatible bcrypt scan (tokens hashed by older code).
    if candidate is None:
        async for user_doc in db[USERS_COLLECTION].find(
            {
                "email_verified": False,
                "verification_token_hash": {"$regex": r"^\$2[aby]\$"},
                "verification_token_expires_at": {"$gt": now},
            }
        ):
            if verify_password(token, user_doc["verification_token_hash"]):
                candidate = user_doc
                break

    if candidate is None:
        await log_activity(
            mongo_state.get_db,
            action="verify_failed",
            email=None,
            ip_hash=ip_hash,
            user_agent=request.headers.get("user-agent"),
            details={"reason": "invalid_or_expired_token"},
        )
        raise HTTPException(status_code=400, detail="Invalid or expired verification token")

    user_id = str(candidate["_id"])
    await db[USERS_COLLECTION].update_one(
        {"_id": candidate["_id"]},
        {
            "$set": {"email_verified": True},
            "$unset": {"verification_token_hash": "", "verification_token_expires_at": ""},
        },
    )

    await log_activity(
        mongo_state.get_db,
        action="verify",
        user_id=user_id,
        email=candidate["email"],
        ip_hash=ip_hash,
        user_agent=request.headers.get("user-agent"),
    )

    # Notify admin when a new account completes email verification
    # (non-sensitive metadata only; failure never crashes verification).
    try:
        send_admin_notification(
            new_user_email=candidate["email"],
            user_id=user_id,
            created_at=now,
            settings=settings,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Admin verification notification failed: %s", redact_secrets(str(error)))

    return {"status": "verified", "email": candidate["email"]}


@app.post("/auth/resend-verification")
async def resend_verification(payload: ResendVerificationRequest, request: Request) -> dict:
    """Resend the verification email for an unverified account (rate limited)."""
    db = await mongo_state.get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB unavailable")

    ip = get_client_ip(request, settings)
    ip_hash = hash_client_ip(ip, settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    doc = await db[USERS_COLLECTION].find_one({"email": payload.email.strip().lower()})
    if doc is None:
        # Don't reveal whether the email exists.
        return {"status": "ok"}

    if doc.get("email_verified", False):
        return {"status": "already_verified"}

    now = datetime.now(UTC)
    last_sent = doc.get("verification_last_sent_at")
    if last_sent and isinstance(last_sent, datetime):
        if last_sent.tzinfo is None:
            last_sent = last_sent.replace(tzinfo=UTC)
        elapsed = (now - last_sent).total_seconds()
        if elapsed < settings.verification_resend_cooldown_seconds:
            raise HTTPException(
                status_code=429,
                detail="VERIFICATION_RESEND_RATE_LIMITED",
                headers={"Retry-After": str(int(settings.verification_resend_cooldown_seconds - elapsed))},
            )

    token = uuid.uuid4().hex
    token_hash = _hash_verification_token(token)
    expires_at = now + timedelta(seconds=settings.verification_token_ttl_seconds)
    await db[USERS_COLLECTION].update_one(
        {"_id": doc["_id"]},
        {
            "$set": {
                "verification_token_hash": token_hash,
                "verification_token_expires_at": expires_at,
                "verification_last_sent_at": now,
            }
        },
    )

    try:
        sent = await asyncio.to_thread(
            send_verification_email,
            to_email=payload.email.strip().lower(),
            verification_token=token,
            frontend_url=_frontend_url(),
            settings=settings,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Resend verification email failed: %s", redact_secrets(str(error)))
        raise HTTPException(status_code=502, detail="Verification email could not be sent.")
    if not sent:
        # SMTP credentials not configured or the upstream mail server rejected
        # the message. Do not pretend the email was sent. The recipient is
        # deliberately not logged: it is user-controlled, and even a masked
        # value would keep taint flowing into the log sink (CodeQL #19/#29).
        logger.warning("Verification email not sent: SMTP not configured or delivery failed")
        raise HTTPException(
            status_code=502,
            detail="Verification email could not be sent. Please try again later or contact support.",
        )

    await log_activity(
        mongo_state.get_db,
        action="resend_verification",
        user_id=str(doc["_id"]),
        email=payload.email,
        ip_hash=ip_hash,
        user_agent=user_agent,
    )

    return {"status": "ok"}


@app.get("/auth/me", response_model=MeResponse)
async def me(
    current_user: dict | None = Depends(get_current_user),  # noqa: B008
) -> MeResponse:
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    # Read email_verified from MongoDB so the value stays fresh after the user
    # verifies their email (the JWT claim can't be updated without re-issuing).
    db = await mongo_state.get_db()
    email_verified = bool(current_user.get("email_verified", False))
    if db is not None:
        doc = await db[USERS_COLLECTION].find_one({"email": current_user["email"]})
        if doc is not None:
            email_verified = bool(doc.get("email_verified", False))
    return MeResponse(
        user_id=current_user["user_id"],
        email=current_user["email"],
        email_verified=email_verified,
    )


# ---------------------------------------------------------------------------
# Misc endpoints
# ---------------------------------------------------------------------------


@app.get("/activity")
async def activity(
    limit: int = 50,
    current_user: dict | None = Depends(get_current_user),  # noqa: B008
) -> dict[str, Any]:
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    items = await get_user_activity(
        mongo_state.get_db,
        user_id=current_user["user_id"],
        limit=limit,
    )
    return {"items": items}


@app.get("/quota")
async def quota(request: Request) -> dict[str, Any]:
    """Read-only remaining free daily quota for an anonymous client id.

    Never creates a document. The same client-id based identity is used by
    /chat so the displayed remainder matches the consumed budget.
    """
    try:
        client_id = validate_client_id(request.headers.get("x-client-id"))
    except ValueError:
        raise HTTPException(status_code=400, detail="INVALID_CLIENT_ID")
    if client_id is None:
        raise HTTPException(status_code=400, detail="INVALID_CLIENT_ID")

    ip = get_client_ip(request, settings)
    try:
        identity_service = IdentityService(lambda: mongo_state.get_db(), settings)
        pepper = await identity_service.pepper()
        identity = identity_service.resolve(client_id, ip, pepper)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error

    quota_service = QuotaService(mongo_state, settings)
    snapshot = await quota_service.remaining(identity)
    return {
        "available": snapshot.available,
        "limit": snapshot.limit,
        "remaining": snapshot.remaining,
        "resets_at": snapshot.resets_at.isoformat(),
    }


@app.get("/health")
async def health() -> dict[str, str]:
    """Readiness probe. Reports MongoDB and quota status."""
    mongo_ok = await mongo_state.ping()
    return {
        "status": "ok",
        "mongodb": "ok" if mongo_ok else "unavailable",
        "quota": "enforced",
    }


# ---------------------------------------------------------------------------
# Chat endpoint (Cloudflare Workers AI, verified users only)
# ---------------------------------------------------------------------------


@app.post("/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    current_user: dict = Depends(require_verified_user),  # noqa: B008
) -> JSONResponse:
    client_id = validate_client_id(request.headers.get("x-client-id"))
    if client_id is None:
        raise HTTPException(status_code=400, detail="INVALID_CLIENT_ID")

    client_ip = get_client_ip(request, settings)
    ip_hash = hash_client_ip(client_ip, settings.jwt_secret_key)
    user_agent = request.headers.get("user-agent")

    user_id = current_user["user_id"]
    user_email = current_user.get("email")
    started_at = time.monotonic()

    # Free tier: server-managed Cloudflare Workers AI credentials + daily quota.
    account_id = (os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    server_token = (os.getenv("CLOUDFLARE_API_TOKEN") or "").strip()
    if not account_id or not server_token:
        raise HTTPException(
            status_code=503,
            detail="FREE_TIER_UNAVAILABLE",
        )

    # Per-process burst limiter (complements persistent daily quotas).
    chat_burst = getattr(request.app.state, "chat_burst", None)
    if chat_burst is not None:
        burst_allowed, burst_retry = await chat_burst.allow(
            client_ip, settings.chat_burst_limit, settings.chat_burst_window_seconds
        )
        if not burst_allowed:
            raise HTTPException(
                status_code=429,
                detail="RATE_LIMITED",
                headers={"Retry-After": str(burst_retry)},
            )

    try:
        identity_service = IdentityService(lambda: mongo_state.get_db(), settings)
        pepper = await identity_service.pepper()
        identity = identity_service.resolve(
            client_id,
            client_ip,
            pepper,
        )
    except RuntimeError as error:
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
                "model": CLOUDFLARE_CHAT_MODEL,
                "question": payload.message,
                "status": "quota_exceeded",
            },
        )
        return JSONResponse(
            status_code=429,
            content={"detail": decision.detail or "Daily free quota exceeded."},
            headers={
                "X-Ratelimit-Limit": str(settings.quota_user_daily_limit),
                "X-Ratelimit-Remaining": "0",
                "X-Ratelimit-Reset": str(int((decision.retry_after or 0) + time.monotonic())),
                "Retry-After": str(decision.retry_after or 0),
            },
        )

    try:
        reply = await _run_agent(payload.message, server_token, CLOUDFLARE_CHAT_MODEL)
    except HTTPException:
        await quota_service.refund(decision)
        raise
    except Exception as error:
        await quota_service.refund(decision)
        ref = uuid.uuid4().hex
        logger.warning("Agent run failed (ref=%s): %s", ref, redact_secrets(str(error)))
        if isinstance(error, CloudflareChatError) and error.daily_quota:
            raise HTTPException(
                status_code=503,
                detail=(
                    "FREE_TIER_QUOTA_EXHAUSTED: The shared daily free AI quota is "
                    "exhausted. Please try again after 00:00 UTC."
                ),
            ) from error
        raise HTTPException(
            status_code=502,
            detail=f"Agent request failed (Reference: {ref}): {redact_secrets(str(error))}",
        ) from error

    response_headers = {
        "X-Ratelimit-Limit": str(settings.quota_user_daily_limit),
        "X-Ratelimit-Remaining": str(decision.remaining),
        "X-Ratelimit-Reset": str(int((decision.retry_after or 0) + time.monotonic())),
    }

    await log_activity(
        mongo_state.get_db,
        action="chat",
        user_id=user_id,
        email=user_email,
        ip_hash=ip_hash,
        user_agent=user_agent,
        details={
            "mode": "free",
            "model": CLOUDFLARE_CHAT_MODEL,
            "question": payload.message,
            "status": "success",
            "remaining_free_queries": decision.remaining,
            "reply_length": len(reply),
            "latency_ms": int((time.monotonic() - started_at) * 1000),
        },
    )
    return JSONResponse(
        status_code=200,
        content={
            "reply": reply,
            "mode": "free",
            "model": CLOUDFLARE_CHAT_MODEL,
            "remaining_free_queries": decision.remaining,
        },
        headers=response_headers,
    )
