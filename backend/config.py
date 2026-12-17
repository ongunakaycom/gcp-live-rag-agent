"""Environment-driven configuration for the backend.

Every value has a safe default so the app can boot for local development, but
production deployments should set the secrets explicitly (see ``.env.example``
and ``README.md``). Malformed numeric values raise at import time instead of
silently falling back to an insecure default.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

# --- Email verification & SMTP ---
DEFAULT_ADMIN_NOTIFY_EMAIL = "info@ongunakay.com"
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 587
DEFAULT_SMTP_FROM = "info@ongunakay.com"
DEFAULT_VERIFICATION_TOKEN_TTL_SECONDS = 15 * 60  # 15 minutes
DEFAULT_VERIFICATION_RESEND_COOLDOWN_SECONDS = 60  # 1 minute

# --- Groq LLM ---
DEFAULT_GROQ_API_BASE = "https://api.groq.com"
# Groq retired llama-3.1-8b-instant and llama-3.3-70b-versatile from the Free
# and Developer plans on 2026-08-16. The GPT-OSS models replace them.
DEFAULT_GROQ_ALLOWED_MODELS = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
)
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_GROQ_FREE_TIER_MODEL = "openai/gpt-oss-20b"


class ConfigError(RuntimeError):
    """Raised when an environment variable is present but invalid."""


def _raw(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _int(name: str, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    value = _raw(name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from error
    if parsed < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {parsed}")
    if maximum is not None and parsed > maximum:
        raise ConfigError(f"{name} must be <= {maximum}, got {parsed}")
    return parsed


def _bool(name: str, default: bool) -> bool:
    value = _raw(name).lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _is_production() -> bool:
    return bool(
        _raw("RENDER")
        or _raw("FLY_APP_NAME")
        or _raw("K_SERVICE")
        or _raw("WEBSITE_INSTANCE_ID")
        or _raw("ENVIRONMENT").lower() in {"production", "prod"}
    )


def _default_trust_proxy() -> bool:
    """Trust forwarding headers only on platforms that terminate TLS for us."""
    explicit = _raw("TRUST_PROXY_HEADERS")
    if explicit:
        return _bool("TRUST_PROXY_HEADERS", False)
    return _is_production()


def _default_allowed_origins() -> list[str]:
    raw = _raw("ALLOWED_ORIGINS") or _raw("CORS_ORIGINS")
    if raw:
        return [origin.rstrip("/") for origin in raw.split(",") if origin.strip()]
    # Deny-by-default: only the local Next.js dev servers are allowed unless
    # ALLOWED_ORIGINS is explicitly configured for production.
    return ["http://localhost:3000", "http://127.0.0.1:3000"]


@dataclass(frozen=True, slots=True)
class Settings:
    # --- MongoDB -----------------------------------------------------------
    mongo_uri: str
    mongo_db_name: str
    mongo_timeout_ms: int

    # --- Free tier quotas --------------------------------------------------
    quota_user_daily_limit: int
    quota_ip_daily_limit: int
    quota_global_daily_limit: int
    quota_fail_mode: str  # "closed" (secure) or "open" (demo availability)
    quota_hash_pepper: str

    # --- Auth (registered-user gate) --------------------------------------
    jwt_secret_key: str
    jwt_algorithm: str
    access_token_expire_minutes: int

    # --- Email verification & SMTP -----------------------------------------
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_app_password: str
    smtp_from: str
    admin_notify_email: str
    verification_token_ttl_seconds: int
    verification_resend_cooldown_seconds: int

    # --- Gmail REST API (OAuth2 HTTPS) -------------------------------------
    gmail_client_id: str
    gmail_client_secret: str
    gmail_refresh_token: str

    # --- Groq LLM ----------------------------------------------------------
    groq_api_key: str
    groq_api_base: str
    groq_model: str
    groq_free_tier_model: str

    # --- Email delivery (Resend HTTPS API preferred, SMTP fallback) -------
    resend_api_key: str

    # --- Google Sign-In (OIDC) -----------------------------------------------
    google_client_id: str

    # --- HTTP / security ---------------------------------------------------
    allowed_origins: list[str]
    trust_proxy_headers: bool
    trusted_proxy_hops: int
    enable_api_docs: bool
    agent_timeout_seconds: int
    max_body_bytes: int
    enable_hsts: bool
    chat_burst_limit: int
    chat_burst_window_seconds: int
    key_save_burst_limit: int
    key_save_burst_window_seconds: int

    @classmethod
    def from_env(cls) -> Settings:
        fail_mode = _raw("QUOTA_FAIL_MODE", "closed").lower()
        if fail_mode not in {"closed", "open"}:
            raise ConfigError("QUOTA_FAIL_MODE must be 'closed' or 'open'")

        db_name = _raw("MONGO_DB_NAME", "gcp_rag_agent")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", db_name):
            raise ConfigError(
                "MONGO_DB_NAME may only contain letters, digits, '_' and '-' (max 63 chars)."
            )

        pepper = _raw("QUOTA_HASH_PEPPER")
        if _is_production() and pepper and len(pepper) < 32:
            raise ConfigError(
                "QUOTA_HASH_PEPPER must be at least 32 characters in production "
                "(or unset, in which case a random pepper is stored in MongoDB)."
            )

        jwt_secret_key = _raw("JWT_SECRET_KEY")
        if _is_production():
            if not jwt_secret_key:
                raise ConfigError("JWT_SECRET_KEY must be set in production.")
            if len(jwt_secret_key) < 32:
                raise ConfigError(
                    "JWT_SECRET_KEY must be at least 32 characters in production."
                )

        mongo_uri = (_raw("MONGO_URI") or _raw("MONGODB_URI")).strip("\"' ") or "mongodb://127.0.0.1:27017"

        return cls(
            mongo_uri=mongo_uri,
            mongo_db_name=db_name,
            mongo_timeout_ms=_int("MONGO_TIMEOUT_MS", 3000, minimum=250, maximum=30000),
            quota_user_daily_limit=_int("DAILY_USER_LIMIT", 3, minimum=1, maximum=1000),
            quota_ip_daily_limit=_int("DAILY_IP_LIMIT", 15, minimum=0, maximum=10000),
            quota_global_daily_limit=_int("DAILY_GLOBAL_LIMIT", 150, minimum=0, maximum=100000),
            quota_fail_mode=fail_mode,
            quota_hash_pepper=pepper,
            allowed_origins=_default_allowed_origins(),
            trust_proxy_headers=_default_trust_proxy(),
            trusted_proxy_hops=_int("TRUSTED_PROXY_HOPS", 1, minimum=0, maximum=10),
            enable_api_docs=_bool("ENABLE_API_DOCS", not _is_production()),
            agent_timeout_seconds=_int("AGENT_TIMEOUT_SECONDS", 120, minimum=10, maximum=600),
            max_body_bytes=_int("MAX_BODY_BYTES", 131_072, minimum=4096, maximum=10_485_760),
            enable_hsts=_bool("ENABLE_HSTS", _default_trust_proxy()),
            chat_burst_limit=_int("CHAT_BURST_LIMIT", 30, minimum=1, maximum=10000),
            chat_burst_window_seconds=_int("CHAT_BURST_WINDOW_SECONDS", 60, minimum=1, maximum=3600),
            key_save_burst_limit=_int("KEY_SAVE_BURST_LIMIT", 5, minimum=1, maximum=100),
            key_save_burst_window_seconds=_int("KEY_SAVE_BURST_WINDOW_SECONDS", 60, minimum=1, maximum=3600),
            jwt_secret_key=jwt_secret_key,
            jwt_algorithm=_raw("JWT_ALGORITHM", "HS256"),
            access_token_expire_minutes=_int("ACCESS_TOKEN_EXPIRE_MINUTES", 60 * 24 * 7, minimum=1, maximum=60 * 24 * 30),
            smtp_host=_raw("SMTP_HOST", DEFAULT_SMTP_HOST),
            smtp_port=_int("SMTP_PORT", DEFAULT_SMTP_PORT, minimum=1, maximum=65535),
            smtp_user=_raw("SMTP_USER") or _raw("SMTP_USERNAME"),
            smtp_app_password=_raw("SMTP_APP_PASSWORD") or _raw("SMTP_PASSWORD"),
            smtp_from=_raw("SMTP_FROM", DEFAULT_SMTP_FROM),
            admin_notify_email=_raw("ADMIN_NOTIFY_EMAIL", DEFAULT_ADMIN_NOTIFY_EMAIL),
            verification_token_ttl_seconds=_int("VERIFICATION_TOKEN_TTL_SECONDS", DEFAULT_VERIFICATION_TOKEN_TTL_SECONDS, minimum=60, maximum=86400),
            verification_resend_cooldown_seconds=_int("VERIFICATION_RESEND_COOLDOWN_SECONDS", DEFAULT_VERIFICATION_RESEND_COOLDOWN_SECONDS, minimum=10, maximum=3600),
            groq_api_key=_raw("GROQ_API_KEY"),
            groq_api_base=_raw("GROQ_API_BASE", DEFAULT_GROQ_API_BASE),
            groq_model=_raw("GROQ_MODEL", DEFAULT_GROQ_MODEL),
            groq_free_tier_model=_raw("GROQ_FREE_TIER_MODEL", DEFAULT_GROQ_FREE_TIER_MODEL),
            gmail_client_id=_raw("GMAIL_CLIENT_ID"),
            gmail_client_secret=_raw("GMAIL_CLIENT_SECRET"),
            gmail_refresh_token=_raw("GMAIL_REFRESH_TOKEN"),
            resend_api_key=_raw("RESEND_API_KEY"),
            google_client_id=_raw("GOOGLE_CLIENT_ID"),
        )


def redact_mongo_uri(uri: str) -> str:
    """Return a log-safe Mongo URI (credentials replaced with ``***``)."""
    try:
        parts = urlsplit(uri)
        if parts.password is None:
            return uri
        netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:  # noqa: BLE001 - redaction must never raise
        return "<unparseable-mongo-uri>"


settings = Settings.from_env()
