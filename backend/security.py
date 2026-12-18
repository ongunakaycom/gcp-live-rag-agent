"""Security helpers shared by the FastAPI app.

This module deliberately contains no database-driver imports so it can be used
by the Mongo layer without a circular dependency. It provides:

* strict client-id / API-key validation,
* privacy-preserving HMAC identifiers (raw IPs are never stored),
* secret redaction for logs and error responses,
* the in-memory burst limiter,
* an ASGI middleware that adds defensive HTTP headers and request ids.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import bcrypt
import jwt
from fastapi import HTTPException, Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from config import Settings

logger = logging.getLogger(__name__)

CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
# Google AI Studio keys are currently 39 characters (AIza + 35), but the
# character class intentionally allows future formats without allowing
# whitespace, quotes or header-injection characters.
API_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._\-]{20,200}$")

SETTINGS_COLLECTION = "security_settings"
PEPPER_DOC_ID = "quota_hash_pepper"

_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{16,}")
_CLOUDFLARE_TOKEN_RE = re.compile(r"\bcf(?:ut|oat|ort)_[A-Za-z0-9_-]{10,}")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/\-]{10,}=*")
_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|token|secret|password|authorization)\b"
    r"\s*[:=]\s*[\"']?([^\s\"',;]{6,})"
)
_MONGO_URI_RE = re.compile(r"mongodb(?:\+srv)?://[^\s\"']+")
_SECRET_PLACEHOLDER = "***REDACTED***"


# ---------------------------------------------------------------------------
# Validation and redaction
# ---------------------------------------------------------------------------

def validate_api_key(raw: str) -> str:
    """Return a trimmed API key or raise ``ValueError`` without echoing it."""
    value = (raw or "").strip()
    if not value:
        raise ValueError("API key is empty.")
    if len(value) > 200:
        raise ValueError("API key is too long.")
    if not API_KEY_PATTERN.fullmatch(value):
        raise ValueError(
            "API key contains invalid characters. Paste only the key itself."
        )
    return value


def validate_client_id(raw: str | None) -> str | None:
    """Validate the anonymous browser id, or return ``None`` when absent."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if not CLIENT_ID_PATTERN.fullmatch(value):
        raise ValueError("Invalid x-client-id header.")
    return value


def parse_bool_header(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def key_hint(api_key: str) -> str:
    """Last four characters, safe to display and store for key identification."""
    return api_key[-4:]


def mask_email(email: Any) -> str:
    """PII-safe representation of an email address for logs and metrics.

    Keeps the first character of the local part and of the domain plus the
    top-level label (``john.doe@example.com`` -> ``j***@e***.com``) and strips
    control characters/whitespace so the value cannot forge log lines.
    """
    value = "".join(
        character
        for character in str(email or "")
        if character.isprintable() and not character.isspace()
    )
    local, _, domain = value.partition("@")
    local_masked = f"{local[:1]}***" if local else "***"
    if not domain:
        return local_masked
    domain_label, _, tld = domain.rpartition(".")
    domain_masked = f"{domain[:1]}***" if not domain_label else f"{domain[:1]}***.{tld or '***'}"
    return f"{local_masked}@{domain_masked}"


def compute_fingerprint(secret: bytes, api_key: str) -> str:
    """Keyed fingerprint used for audit/deduplication (never the raw key)."""
    return hmac.new(secret, api_key.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def redact_secrets(text: Any, *, limit: int = 600) -> str:
    """Remove API keys, bearer tokens and Mongo URIs from a log/error string."""
    if text is None:
        return ""
    value = str(text)

    value = _MONGO_URI_RE.sub("mongodb://***REDACTED***", value)
    value = _GOOGLE_KEY_RE.sub("AIza***REDACTED***", value)
    value = _CLOUDFLARE_TOKEN_RE.sub("cf***REDACTED***", value)
    value = _BEARER_RE.sub(r"\1***REDACTED***", value)
    value = _ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}={_SECRET_PLACEHOLDER}", value)
    if len(value) > limit:
        value = value[:limit] + "..."
    return value


def utcnow() -> datetime:
    return datetime.now(UTC)


def utc_day(now: datetime | None = None) -> str:
    moment = now or utcnow()
    return moment.astimezone(UTC).strftime("%Y-%m-%d")


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    moment = (now or utcnow()).astimezone(UTC)
    reset = datetime.combine(
        moment.date() + timedelta(days=1),
        datetime.min.time(),
        tzinfo=UTC,
    )
    return max(1, int((reset - moment).total_seconds()))


# ---------------------------------------------------------------------------
# Client identity (anonymous browser id + IP fallback)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ResolvedIdentity:
    client_id: str | None
    ip: str
    subject_key: str
    subject_hash: str
    ip_hash: str
    user_id: str | None = None
    user_email: str | None = None

    @property
    def has_client_id(self) -> bool:
        return self.client_id is not None

    @property
    def is_authenticated(self) -> bool:
        return self.user_id is not None


def get_client_ip(request: Request, settings: Settings) -> str:
    """Extract a normalized client IP, trusting proxy headers only when enabled."""
    candidates: list[str] = []

    if settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            parts = [part.strip() for part in forwarded.split(",") if part.strip()]
            # Take the entry added by the outermost trusted proxy. Taking the
            # left-most value would let clients spoof the quota key by sending
            # their own X-Forwarded-For header.
            if parts:
                index = -min(settings.trusted_proxy_hops, len(parts))
                candidates.append(parts[index])

    if request.client and request.client.host:
        candidates.append(request.client.host)

    for candidate in candidates:
        try:
            parsed = ipaddress.ip_address(candidate)
            if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
                parsed = parsed.ipv4_mapped
            return str(parsed)
        except ValueError:
            continue
    return "unknown"


class IdentityService:
    """Build HMAC identifiers without ever persisting raw IPs or client ids.

    The pepper comes from ``QUOTA_HASH_PEPPER`` when configured. Otherwise a
    random 32-byte pepper is generated once and stored in MongoDB so quota
    documents remain stable across restarts and replicas.
    """

    def __init__(
        self,
        db_getter: Callable[[], Awaitable[Any]],
        settings: Settings,
    ) -> None:
        self._db_getter = db_getter
        self._settings = settings
        self._pepper: bytes | None = None
        self._lock = asyncio.Lock()

    async def pepper(self) -> bytes:
        if self._pepper is not None:
            return self._pepper

        env_pepper = self._settings.quota_hash_pepper
        if env_pepper:
            self._pepper = env_pepper.encode("utf-8")
            return self._pepper

        async with self._lock:
            if self._pepper is not None:
                return self._pepper

            db = await self._db_getter()
            if db is None:
                raise RuntimeError(
                    "MongoDB is required to derive quota identifiers when "
                    "QUOTA_HASH_PEPPER is not set."
                )

            from pymongo import ReturnDocument
            from pymongo.errors import DuplicateKeyError

            for _ in range(2):
                try:
                    doc = await db[SETTINGS_COLLECTION].find_one_and_update(
                        {"_id": PEPPER_DOC_ID},
                        {
                            "$setOnInsert": {
                                "pepper": os.urandom(32),
                                "created_at": utcnow(),
                            }
                        },
                        upsert=True,
                        return_document=ReturnDocument.AFTER,
                    )
                    if doc and isinstance(doc.get("pepper"), (bytes, bytearray)):
                        self._pepper = bytes(doc["pepper"])
                        return self._pepper
                except DuplicateKeyError:
                    continue

                doc = await db[SETTINGS_COLLECTION].find_one({"_id": PEPPER_DOC_ID})
                if doc and isinstance(doc.get("pepper"), (bytes, bytearray)):
                    self._pepper = bytes(doc["pepper"])
                    return self._pepper

            raise RuntimeError("Could not initialize the quota hash pepper in MongoDB.")

    def resolve(
        self,
        client_id: str | None,
        ip: str,
        pepper: bytes,
        *,
        user_id: str | None = None,
        user_email: str | None = None,
    ) -> ResolvedIdentity:
        if user_id:
            subject_key = f"user:{user_id}"
        elif client_id:
            subject_key = f"cid:{client_id}"
        else:
            subject_key = f"ip:{ip}"
        subject_hash = hmac.new(
            pepper, subject_key.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        ip_hash = hmac.new(
            pepper, f"ip:{ip}".encode(), hashlib.sha256
        ).hexdigest()[:16]
        return ResolvedIdentity(
            client_id=client_id,
            ip=ip,
            subject_key=subject_key,
            subject_hash=subject_hash,
            ip_hash=ip_hash,
            user_id=user_id,
            user_email=user_email,
        )

    async def from_request(self, request: Request) -> ResolvedIdentity:
        client_id = validate_client_id(request.headers.get("x-client-id"))
        ip = get_client_ip(request, self._settings)
        pepper = await self.pepper()
        return self.resolve(client_id, ip, pepper)


# ---------------------------------------------------------------------------
# In-memory burst limiter (complements the persistent daily quotas)
# ---------------------------------------------------------------------------

class InMemoryBurstLimiter:
    """Small fixed-window limiter; per-process and intentionally best effort."""

    def __init__(self, max_keys: int = 20_000) -> None:
        self._hits: dict[str, list[float]] = {}
        self._lock = asyncio.Lock()
        self._max_keys = max_keys
        self._calls = 0

    async def allow(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        async with self._lock:
            self._calls += 1
            if self._calls % 250 == 0:
                self._purge(now)

            bucket = self._hits.setdefault(key, [])
            cutoff = now - window_seconds
            while bucket and bucket[0] <= cutoff:
                bucket.pop(0)

            if len(bucket) >= limit:
                retry_after = max(1, int(bucket[0] + window_seconds - now))
                return False, retry_after

            bucket.append(now)
            return True, 0

    def _purge(self, now: float) -> None:
        if len(self._hits) <= self._max_keys:
            return
        stale = [key for key, bucket in self._hits.items() if not bucket or bucket[-1] < now - 3600]
        for key in stale:
            self._hits.pop(key, None)


# ---------------------------------------------------------------------------
# ASGI middleware: request id, body-size guard, defensive headers
# ---------------------------------------------------------------------------

class SecurityMiddleware:
    """Pure ASGI middleware (no BaseHTTPMiddleware buffering side effects)."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        incoming_id = headers.get("x-request-id", "")
        request_id = (
            incoming_id
            if REQUEST_ID_PATTERN.fullmatch(incoming_id)
            else uuid.uuid4().hex
        )
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        path = str(scope.get("path", ""))
        is_api_docs = path.startswith(("/docs", "/redoc", "/openapi.json"))

        content_length = headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > self.settings.max_body_bytes:
                    response = JSONResponse(
                        {"detail": "Request body is too large."},
                        status_code=413,
                    )
                    response.headers["X-Request-ID"] = request_id
                    response.headers["Cache-Control"] = "no-store"
                    response.headers["X-Content-Type-Options"] = "nosniff"
                    await response(scope, receive, send)
                    return
            except ValueError:
                pass

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                self._setdefault(mutable, "X-Content-Type-Options", "nosniff")
                self._setdefault(mutable, "X-Frame-Options", "DENY")
                self._setdefault(mutable, "Referrer-Policy", "no-referrer")
                self._setdefault(
                    mutable,
                    "Permissions-Policy",
                    "geolocation=(), microphone=(), camera=(), payment=()",
                )
                if not is_api_docs:
                    # The JSON API never needs to load resources. Exempt the
                    # interactive docs so /docs still renders in development.
                    self._setdefault(
                        mutable,
                        "Content-Security-Policy",
                        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
                    )
                self._setdefault(mutable, "Cross-Origin-Opener-Policy", "same-origin")
                self._setdefault(mutable, "Cache-Control", "no-store")
                self._setdefault(mutable, "Pragma", "no-cache")
                self._setdefault(mutable, "X-Request-ID", request_id)
                if self.settings.enable_hsts:
                    self._setdefault(
                        mutable,
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    )
            await send(message)

        received_bytes = 0

        async def limited_receive() -> Message:
            """Enforce the body limit even for chunked requests.

            A Content-Length check alone can be bypassed with
            ``Transfer-Encoding: chunked``, so count the bytes actually read.
            The HTTPException is handled by FastAPI's exception middleware and
            still passes through ``send_wrapper`` for the security headers.
            """
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.settings.max_body_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail="Request body is too large.",
                    )
            return message

        await self.app(scope, limited_receive, send_wrapper)

    @staticmethod
    def _setdefault(headers: MutableHeaders, key: str, value: str) -> None:
        if key not in headers:
            headers[key] = value


# ---------------------------------------------------------------------------
# User database operations (MongoDB)
# ---------------------------------------------------------------------------

async def get_user_by_email(
    email: str,
    db_getter: Callable[[], Awaitable[Any]],
) -> dict | None:
    """Fetch a user document by email address."""
    db = await db_getter()
    if db is None:
        return None
    try:
        doc = await db[USERS_COLLECTION].find_one({"email": email})
        return doc
    except Exception as error:  # noqa: BLE001
        logger.warning("MongoDB user lookup failed: %s", error)
        return None


def verify_password_plain(password: str, hashed: str) -> bool:
    """Verify a plaintext password against a bcrypt hash."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


async def authenticate_user(
    email: str,
    password: str,
    db_getter: Callable[[], Awaitable[Any]],
    *,
    settings: Settings,
) -> str | None:
    """Verify user credentials and return a JWT token if valid."""
    doc = await get_user_by_email(email, db_getter)
    if doc is None:
        return None
    if not verify_password_plain(password, doc["password_hash"]):
        return None
    return create_access_token(
        data={"sub": str(doc["_id"]), "email": doc["email"]},
        settings=settings,
    )


# ---------------------------------------------------------------------------
# Password hashing and JWT auth helpers
# ---------------------------------------------------------------------------

USERS_COLLECTION = "users"


def hash_password(password: str) -> str:
    """Hash a plaintext password with bcrypt."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    """Verify a plaintext password against a bcrypt hash."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(
    data: dict,
    expires_delta: timedelta | None = None,
    *,
    settings: Settings,
) -> str:
    """Create a signed JWT access token."""
    to_encode = data.copy()
    expire = datetime.now(UTC) + (
        expires_delta or timedelta(minutes=settings.access_token_expire_minutes)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str, *, settings: Settings) -> dict:
    """Decode and verify a JWT access token. Raises ``jwt.PyJWTError`` on failure."""
    return jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])


def extract_bearer_token(authorization: str | None) -> str | None:
    """Extract the bearer token from an ``Authorization`` header."""
    if not authorization:
        return None
    parts = authorization.strip().split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None
