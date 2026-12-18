from __future__ import annotations

import asyncio
import os
import uuid

import httpx
import pytest
import pytest_asyncio

# Important: environment variables must be set before importing backend modules
# because config.Settings is evaluated at import time.
TEST_DB_NAME = f"gcp_rag_test_{uuid.uuid4().hex[:10]}"

os.environ.setdefault("MONGO_URI", "mongodb://127.0.0.1:27017")
os.environ["MONGO_DB_NAME"] = TEST_DB_NAME
os.environ.setdefault("QUOTA_HASH_PEPPER", "test-quota-pepper")
os.environ.setdefault("CLOUDFLARE_ACCOUNT_ID", "test-cloudflare-account")
os.environ.setdefault("CLOUDFLARE_API_TOKEN", "cfut_" + "T" * 32)
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-that-is-long-enough")
os.environ.setdefault("DAILY_IP_LIMIT", "0")
os.environ.setdefault("DAILY_GLOBAL_LIMIT", "500")
os.environ.setdefault("MAX_BODY_BYTES", "4096")
os.environ.setdefault("ALLOWED_ORIGINS", "http://localhost:3000")
os.environ.setdefault("TRUST_PROXY_HEADERS", "false")
os.environ.setdefault("ENABLE_HSTS", "false")
os.environ.setdefault("ENABLE_API_DOCS", "false")
os.environ["GOOGLE_CLIENT_ID"] = "test-google-client-id.apps.googleusercontent.com"


def new_client_id() -> str:
    return f"test-{uuid.uuid4().hex}"


@pytest.fixture(scope="session", autouse=True)
def drop_test_database():
    yield
    # Best-effort cleanup: never let teardown failures fail the test session.
    try:
        from pymongo import MongoClient

        client = MongoClient(os.environ["MONGO_URI"], serverSelectionTimeoutMS=3000)
        client.drop_database(TEST_DB_NAME)
        client.close()
    except Exception:  # noqa: BLE001, S110 - teardown must not fail the session
        pass


@pytest_asyncio.fixture
async def mongo_state():
    from mongo import MongoState

    state = MongoState(os.environ["MONGO_URI"], TEST_DB_NAME)
    connected = await state.connect()
    if not connected:
        pytest.skip("MongoDB is not running on MONGO_URI")
    yield state
    await state.close()


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch):
    import main
    from security import InMemoryBurstLimiter

    # Fresh per-test primitives: the event loop is function-scoped and these
    # asyncio objects bind to the loop on first use.
    main._agent_lock = asyncio.Lock()

    async with main.app.router.lifespan_context(main.app):
        db = await main.mongo_state.get_db()
        if db is not None:
            for name in ("quota_usage", "security_settings", "users"):
                await db[name].delete_many({})
        main.app.state.chat_burst = InMemoryBurstLimiter()

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http_client:
            yield http_client


@pytest.fixture
def fake_agent(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, str]] = []

    async def fake_run_agent(message: str, api_key: str, model_id: str) -> str:
        calls.append({"message": message, "api_key": api_key, "model": model_id})
        return (
            "### Answer\n\nUse `gcloud run deploy`.\n\n"
            "## Sources\n- https://cloud.google.com/run/docs"
        )

    monkeypatch.setattr("main._run_agent", fake_run_agent)
    return calls
