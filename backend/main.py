"""FastAPI entrypoint for the GCP & Kubernetes Live RAG Agent.

Endpoints:
    GET  /health  - readiness probe used by the frontend to wake the server
    POST /chat    - run the Google ADK agent (BYOK or Free Tier mode)
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types as genai_types
from pydantic import BaseModel, Field

from agent.rag_tool import make_rag_tool
from rate_limiter import limiter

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
)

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


@app.post("/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    x_gemini_api_key: Optional[str] = Header(default=None, alias="x-gemini-api-key"),
) -> ChatResponse:
    user_key = (x_gemini_api_key or "").strip()
    client_ip = _client_ip(request)

    if user_key:
        # BYOK mode: no quota, user's own key and model choice.
        model_id = payload.model if payload.model in ALLOWED_BYOK_MODELS else DEFAULT_BYOK_MODEL
        api_key = user_key
        mode = "byok"
        remaining = None
    else:
        # Free tier mode: server demo key, economic model, IP + global quota.
        server_key = os.getenv("SERVER_DEMO_API_KEY", "").strip()
        if not server_key:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Free tier is temporarily unavailable because no server demo "
                    "key is configured. Please use your own Gemini API key."
                ),
            )
        allowed, error_message, remaining = limiter.check(client_ip)
        if not allowed:
            raise HTTPException(status_code=429, detail=error_message)
        model_id = FREE_TIER_MODEL
        api_key = server_key
        mode = "free"

    try:
        async with _agent_lock:
            reply = await _run_agent(payload.message, api_key, model_id)
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001 - normalize upstream failures
        logger.warning("Agent run failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail=f"Agent request failed: {error}",
        ) from error

    response = ChatResponse(
        reply=reply,
        mode=mode,
        model=model_id,
        remaining_free_queries=remaining,
    )
    if remaining is not None:
        response_headers = {
            "X-RateLimit-Limit": "3",
            "X-RateLimit-Remaining": str(remaining),
        }
        return JSONResponse(content=response.model_dump(), headers=response_headers)
    return response
