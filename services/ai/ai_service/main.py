"""JARVIS AI Service — FastAPI application."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, Field

from .completion import AIResponse, build_memory_context, get_ai_response
from .config import settings
from .ollama import OllamaHealth, check_ollama_health
from .truthfulness import guard_response

# Without this the root logger sits at WARNING, so every logger.info in this
# service is discarded -- including "Ollama healthy" and the warm-up result.
# That silence is part of what made the 2026-08-31 outage hard to diagnose:
# only warnings and errors were ever visible in docker compose logs.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

logger = logging.getLogger(__name__)

# ── Module-level health state ──
_ollama_health: OllamaHealth | None = None
# Wall-clock timestamp (time.perf_counter()) of the start of the current
# outage, so a recovery log can report how long it lasted. None while healthy.
_unavailable_since: float | None = None
# /chat must not trust an arbitrarily old snapshot (e.g. one taken before a
# model was created in Ollama) — only /health used to refresh this cache, so
# a container that never gets a /health hit would stay wrong indefinitely.
HEALTH_CACHE_TTL_SECONDS = 30


def _update_health(new_health: OllamaHealth) -> OllamaHealth:
    """Store a freshly-checked health snapshot, logging only on a real
    available <-> unavailable transition -- not on every poll. A four-minute
    outage should be one readable log line each way, not one per check.
    """
    global _ollama_health, _unavailable_since
    previous = _ollama_health
    if previous is None:
        # First check of this process. lifespan() already logs the initial
        # state, so just seed the outage clock if we're starting down.
        if not new_health.available:
            _unavailable_since = time.perf_counter()
    elif previous.available and not new_health.available:
        _unavailable_since = time.perf_counter()
        logger.error(f"OLLAMA_DOWN reason={new_health.error or 'unavailable'}")
    elif not previous.available and new_health.available:
        duration = (
            time.perf_counter() - _unavailable_since
            if _unavailable_since is not None
            else None
        )
        _unavailable_since = None
        if duration is not None:
            logger.info(f"OLLAMA_RECOVERED after {duration:.1f}s outage")
        else:
            logger.info("OLLAMA_RECOVERED")
    _ollama_health = new_health
    return new_health


def _get_fresh_health() -> OllamaHealth:
    is_stale = (
        _ollama_health is None
        or time.perf_counter() - _ollama_health.checked_at > HEALTH_CACHE_TTL_SECONDS
    )
    if is_stale:
        return _update_health(check_ollama_health(settings.ollama_base_url, settings.timeout_seconds))
    return _ollama_health


# ── Request/Response models ──

class ChatRequest(BaseModel):
    text: str
    chat_history: list[dict[str, str]] = Field(default_factory=list)
    owner_name: str = ""
    config: dict[str, Any] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    spoken_text: str
    full_text: str
    model_used: str = ""
    error: str = ""


class HealthResponse(BaseModel):
    status: str
    detail: str = ""
    models: list[str] = Field(default_factory=list)
    # The configured model, so a client preflight can check it is actually
    # present in `models` rather than just that Ollama answered.
    model: str = ""


WARMUP_PROMPT = "hi"


async def _warm_up_model() -> None:
    """Pull the model into VRAM with one trivial inference.

    The first real call otherwise pays the load cost -- 10.5s was measured
    in session 2, which is the difference between a demo that feels alive
    and one that looks broken. Runs in the background: startup never waits
    on it, and a failure is logged and dropped, since the health check has
    already reported whether Ollama is reachable.
    """
    started = time.perf_counter()
    try:
        await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: get_ai_response(WARMUP_PROMPT, health=_ollama_health),
        )
        logger.info(
            "Model warm-up complete in %.2fs model=%s",
            time.perf_counter() - started,
            settings.model,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Model warm-up failed (not fatal): %s", exc)


# ── Lifespan ──

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _ollama_health
    _ollama_health = _update_health(
        check_ollama_health(settings.ollama_base_url, settings.timeout_seconds)
    )
    if _ollama_health.available:
        logger.info(f"Ollama healthy: models={sorted(_ollama_health.models)}")
        warmup_task = asyncio.create_task(_warm_up_model())
    else:
        logger.warning(f"Ollama unavailable: {_ollama_health.error}")
        warmup_task = None
    yield
    if warmup_task is not None and not warmup_task.done():
        warmup_task.cancel()


app = FastAPI(title="JARVIS AI Service", version="1.0.0", lifespan=lifespan)


# ── Health ──

@app.get("/health", response_model=HealthResponse)
async def health():
    global _ollama_health
    _ollama_health = _update_health(
        check_ollama_health(settings.ollama_base_url, settings.timeout_seconds)
    )
    if _ollama_health.available:
        return HealthResponse(
            status="ok",
            detail="Ollama is available",
            models=sorted(_ollama_health.models),
            model=settings.model,
        )
    return HealthResponse(
        status="degraded" if _ollama_health.degraded else "unavailable",
        detail=_ollama_health.error,
        model=settings.model,
    )


# ── Fetch memories from memory service ──

async def _fetch_memories() -> list[dict]:
    started_at = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{settings.memory_service_url}/memories")
            elapsed = time.perf_counter() - started_at
            if response.status_code == 200:
                logger.info(f"Fetched memories in {elapsed:.2f}s")
                return response.json()
            logger.warning(
                f"Memory fetch returned {response.status_code} after {elapsed:.2f}s"
            )
    except Exception as exc:
        elapsed = time.perf_counter() - started_at
        logger.warning(
            f"Failed to fetch memories after {elapsed:.2f}s ({type(exc).__name__}): {exc}"
        )
    return []


# ── Chat endpoint ──

@app.post("/chat", response_model=ChatResponse)
async def chat(body: ChatRequest):
    # Fetch memory context from memory service
    memories = await _fetch_memories()
    memory_context = build_memory_context(memories)
    health = _get_fresh_health()

    # Get AI response (synchronous — runs in threadpool via FastAPI)
    import asyncio
    loop = asyncio.get_event_loop()
    result: AIResponse = await loop.run_in_executor(
        None,
        lambda: get_ai_response(
            body.text,
            chat_history=body.chat_history,
            owner_name=body.owner_name,
            memory_context=memory_context,
            health=health,
        ),
    )

    # The model has no clock or timezone data, so any current time/date it
    # produces is fabricated. Replace such answers with an honest refusal.
    # See truthfulness.py for why this guards the output, not the input.
    spoken_text, full_text, _blocked_rule = guard_response(
        result.spoken_text, result.full_text
    )

    return ChatResponse(
        spoken_text=spoken_text,
        full_text=full_text,
        model_used=result.model_used,
        error=result.error,
    )
