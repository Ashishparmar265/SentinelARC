#!/usr/bin/env python3
"""
Async Main Application - FastAPI Service Edition
"""

import asyncio
import logging
import os
import secrets
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))

from src.agents.async_base_agent import generate_task_id
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.agents.async_logger_agent import AsyncLoggerAgent
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent
from src.database import SessionLocal, Workflow, init_db
from src.message_bus.rabbitmq_bus import RabbitMQBus
from src.protocols.acp_schema import ACPMessage, ACPMsgType, TaskAssignPayload

# Global state for agents (initialized during FastAPI lifespan)
state = {
    "message_bus": None,
    "agents": [],
    "orchestrator": None,
    "initialized": False,
    "init_error": None,
}

class ResearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)
    user_id: int
    task_id: str = "default_task"

    @field_validator("query")
    @classmethod
    def validate_query_not_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("query must not be empty")
        if len(stripped) > 1000:
            raise ValueError("query must be at most 1000 characters")
        return stripped


class GeneralChatRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    model: str = Field(..., min_length=1, max_length=128)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=20)
    user_id: int

    @field_validator("query")
    @classmethod
    def validate_chat_query_not_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("query must not be empty")
        if len(stripped) > 4000:
            raise ValueError("query must be at most 4000 characters")
        return stripped


def validate_required_env() -> str:
    """Verify INTERNAL_API_KEY is configured before accepting requests."""
    key = os.getenv("INTERNAL_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "INTERNAL_API_KEY environment variable must be set to start SentinelARC API."
        )
    return key


def get_allowed_chat_models() -> set[str]:
    raw = os.getenv(
        "ALLOWED_CHAT_MODELS",
        "qwen/qwen3.8-27b,openai/gpt-oss-20b,openai/gpt-oss-120b",
    )
    return {m.strip() for m in raw.split(",") if m.strip()}


async def verify_internal_key(
    x_internal_key: str | None = Header(default=None, alias="X-Internal-Key")
) -> str:
    """Require X-Internal-Key header matching INTERNAL_API_KEY."""
    expected = os.getenv("INTERNAL_API_KEY", "").strip()
    if not expected:
        raise HTTPException(
            status_code=500,
            detail="Server misconfigured: INTERNAL_API_KEY is not set",
        )
    if not x_internal_key or not secrets.compare_digest(x_internal_key, expected):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing X-Internal-Key",
        )
    return x_internal_key

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

async def initialize_system_with_retry(max_delay: float = 60.0) -> None:
    """
    Keep trying to initialize until it succeeds.

    A transient RabbitMQ outage at boot must not leave the API "initializing" forever: each failure is
    logged, recorded in state["init_error"] (surfaced by /health) and retried with capped backoff.
    """
    delay = 2.0
    while not state["initialized"]:
        await initialize_system()
        if state["initialized"]:
            return
        logger.warning(f"System initialization failed; retrying in {delay:.0f}s ({state.get('init_error')})")
        await asyncio.sleep(delay)
        delay = min(max_delay, delay * 2)


async def initialize_system():
    """Connects to RabbitMQ via aio-pika and optionally starts in-process agents."""
    if state["initialized"]:
        return

    load_dotenv()
    init_db()
    rabbitmq_url = os.getenv("RABBITMQ_URL", "").strip()
    if not rabbitmq_url:
        raise RuntimeError("RABBITMQ_URL environment variable must be set.")
    mcp_servers: dict[str, str] = {}

    try:
        logger.info("📡 Connecting to RabbitMQ (aio-pika)...")
        state["message_bus"] = RabbitMQBus(rabbitmq_url)
        if not await state["message_bus"].connect():
            raise RuntimeError("RabbitMQ connection failed")

        if os.getenv("RUN_IN_PROCESS_AGENTS", "false").lower() == "true":
            logger.info("🤖 Initializing Multi-Agent Swarm in-process...")
            state["agents"] = [
                AsyncOrchestratorAgent("orchestrator", state["message_bus"], mcp_servers),
                AsyncSearchAgent("search_agent", state["message_bus"], mcp_servers),
                AsyncExtractionAgent("extraction_agent", state["message_bus"], mcp_servers),
                AsyncFactCheckerAgent("fact_checker_agent", state["message_bus"], mcp_servers),
                AsyncSynthesisAgent("synthesis_agent", state["message_bus"], mcp_servers),
                AsyncFileSaveAgent("file_save_agent", state["message_bus"], mcp_servers),
                AsyncLoggerAgent("logger_agent", state["message_bus"], mcp_servers),
            ]
            await asyncio.gather(*[agent.start() for agent in state["agents"]])
            state["orchestrator"] = state["agents"][0]
        else:
            state["agents"] = []
            state["orchestrator"] = None
            logger.info("🐇 API gateway connected to RabbitMQ; agent workers run in separate processes.")

        state["initialized"] = True
        state["init_error"] = None
        logger.info("✅ System Ready and Listening on Port 8000")
    except Exception as e:
        state["init_error"] = str(e) or e.__class__.__name__
        logger.error(f"Failed to initialize system: {e}")
        bus = state.get("message_bus")
        if bus is not None and callable(getattr(bus, "disconnect", None)):
            try:
                await bus.disconnect()
            except Exception as bus_err:
                logger.debug(f"Error disconnecting bus after failed init: {bus_err}")
        state["message_bus"] = None

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize RabbitMQ/agents on startup and clean up resources on shutdown."""
    load_dotenv()
    validate_required_env()

    init_task = asyncio.create_task(initialize_system_with_retry())
    metrics_task = None

    if os.getenv("METRICS_ENABLED", "false").lower() == "true":
        from src.agents.async_base_agent import start_metrics_server

        metrics_task = asyncio.create_task(start_metrics_server(9090))
        logger.info("Prometheus metrics server task started on port 9090")

    try:
        yield
    finally:
        if not init_task.done():
            init_task.cancel()
        if metrics_task and not metrics_task.done():
            metrics_task.cancel()
        for agent in state.get("agents") or []:
            try:
                await agent.stop()
            except Exception as stop_err:
                logger.warning(f"Error stopping agent on shutdown: {stop_err}")
        bus = state.get("message_bus")
        if bus is not None and callable(getattr(bus, "disconnect", None)):
            try:
                await bus.disconnect()
            except Exception as bus_err:
                logger.warning(f"Error disconnecting message bus on shutdown: {bus_err}")


app = FastAPI(title="SentinelARC API", lifespan=lifespan)


@app.get("/health")
async def health(response: Response):
    bus = state.get("message_bus")
    bus_ok = bool(bus and getattr(bus, "is_connected", False))
    orch = state.get("orchestrator")
    ready = bool(state["initialized"] and (orch is not None or bus_ok))
    if not ready:
        # 503 lets Docker healthchecks and load balancers see the API is not serving research yet.
        response.status_code = 503
    return {
        "status": "healthy" if ready else "initializing",
        "init_error": None if ready else state.get("init_error"),
        "mode": "in-process" if orch is not None else "distributed-workers",
        "bus_connected": bus_ok,
        "agents_active": len(state["agents"]),
        "orchestrator_ready": orch is not None or bus_ok,
    }

def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def check_workflow_limits(
    user_id: int,
    active_workflows: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """
    Enforce per-user concurrent (default 1), per-user hourly (env), and global concurrent (default 3) limits.
    Returns a user-facing rejection message if blocked, else None.
    """
    max_user_concurrent = _int_env("MAX_USER_CONCURRENT_WORKFLOWS", 1)
    max_user_hourly = _int_env("MAX_USER_WORKFLOWS_PER_HOUR", 10)
    max_global_concurrent = _int_env("MAX_CONCURRENT_WORKFLOWS", 3)
    stale_minutes = _int_env("STALE_WORKFLOW_MINUTES", 15)

    now = datetime.now(UTC)
    one_hour_ago = now - timedelta(hours=1)
    stale_cutoff = now - timedelta(minutes=stale_minutes)

    def _as_utc(dt: datetime | None) -> datetime | None:
        if dt is None:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)

    active_by_id: dict[str, int] = {}
    if isinstance(active_workflows, dict):
        for tid, wf in active_workflows.items():
            if wf.get("status") == "in_progress":
                ts = _as_utc(wf.get("updated_at") or wf.get("start_time"))
                if ts is None or ts >= stale_cutoff:
                    active_by_id[tid] = wf.get("user_id", 0)

    db = SessionLocal()
    try:
        for row in db.query(Workflow).filter(Workflow.status == "in_progress").all():
            ts = _as_utc(row.updated_at or row.created_at)
            if ts is not None and ts < stale_cutoff:
                continue
            active_by_id[row.task_id] = row.user_id

        user_active = sum(1 for uid in active_by_id.values() if uid == user_id)
        if user_active >= max_user_concurrent:
            return (
                f"You already have an active research workflow running (limit: {max_user_concurrent}). "
                "Please wait for it to finish or stop it first."
            )

        global_active = len(active_by_id)
        if global_active >= max_global_concurrent:
            return (
                f"System capacity reached ({max_global_concurrent} concurrent research workflows running). "
                "Please try again shortly."
            )

        hourly_count = (
            db.query(Workflow)
            .filter(Workflow.user_id == user_id, Workflow.created_at >= one_hour_ago)
            .count()
        )
        if hourly_count >= max_user_hourly:
            return (
                f"Hourly research limit reached ({max_user_hourly} per hour). "
                "Please try again later."
            )
    finally:
        db.close()

    return None


def discard_undispatched_workflow(task_id: str) -> None:
    """Delete a workflow row whose TASK_ASSIGN message never reached RabbitMQ."""
    db = SessionLocal()
    try:
        db.query(Workflow).filter(Workflow.task_id == task_id, Workflow.status == "in_progress").delete()
        db.commit()
    finally:
        db.close()


def register_workflow_in_db(query: str, user_id: int, task_id: str | None = None) -> str:
    """Persist an initial in_progress workflow row in SQLite before dispatching to RabbitMQ."""
    if not task_id or task_id == "default_task":
        task_id = generate_task_id()
    now = datetime.now(UTC)
    db = SessionLocal()
    try:
        existing = db.query(Workflow).filter(Workflow.task_id == task_id).first()
        if existing is None:
            db.add(
                Workflow(
                    task_id=task_id,
                    user_id=user_id,
                    query=query,
                    status="in_progress",
                    stage="search",
                    stage_started_at=now,
                    search_retries=0,
                    fallback_dispatched=False,
                    search_results_json="[]",
                    extracted_content_json="[]",
                    synthesis_report_json="{}",
                    grounding_results_json="{}",
                    created_at=now,
                    updated_at=now,
                )
            )
            db.commit()
    finally:
        db.close()
    return task_id


@app.post("/research")
async def start_research(
    request: ResearchRequest,
    background_tasks: BackgroundTasks,
    _: str = Depends(verify_internal_key),
):
    orch = state["orchestrator"]
    bus = state.get("message_bus")
    bus_ready = bool(state["initialized"] and bus and getattr(bus, "is_connected", False))
    if not orch and not bus_ready:
        raise HTTPException(status_code=503, detail="System initializing, please wait...")

    orch_active = getattr(orch, "active_workflows", None) if orch is not None else None
    rejection = check_workflow_limits(
        request.user_id,
        orch_active if isinstance(orch_active, dict) else None,
    )
    if rejection:
        raise HTTPException(status_code=429, detail=rejection)

    task_id = request.task_id if request.task_id and request.task_id != "default_task" else generate_task_id()
    if orch is not None:
        if isinstance(orch_active, dict) and callable(getattr(orch, "register_workflow", None)):
            task_id = orch.register_workflow(request.query, request.user_id, task_id)
        logger.info(f"📥 Received Research Request: {request.query} from User {request.user_id} (task_id: {task_id})")
        background_tasks.add_task(orch.start_research, request.query, request.user_id, task_id)
    else:
        task_id = register_workflow_in_db(request.query, request.user_id, task_id)
        msg = ACPMessage(
            sender_id="api_gateway",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="start_research",
                task_data={
                    "query": request.query,
                    "user_id": request.user_id,
                    "task_id": task_id,
                },
                priority=1,
            ).model_dump(),
        )
        try:
            await bus.publish_message(msg)
        except Exception as publish_err:
            # Nothing was dispatched: drop the row so the user is not locked out by the concurrency limit
            # (and the failed attempt does not count toward the hourly limit).
            discard_undispatched_workflow(task_id)
            logger.error(f"Failed to dispatch research task {task_id} to RabbitMQ: {publish_err}")
            raise HTTPException(
                status_code=503,
                detail="Research service is temporarily unavailable. Please try again shortly.",
            ) from publish_err
        logger.info(
            f"📥 Dispatched Research Request via RabbitMQ: {request.query} "
            f"from User {request.user_id} (task_id: {task_id})"
        )

    return {
        "status": "task_received",
        "task_id": task_id,
        "query": request.query
    }

@app.post("/general_chat")
async def general_chat(
    request: GeneralChatRequest,
    _: str = Depends(verify_internal_key),
):
    allowed_models = get_allowed_chat_models()
    if request.model not in allowed_models:
        raise HTTPException(
            status_code=400,
            detail=f"Model '{request.model}' is not in ALLOWED_CHAT_MODELS.",
        )

    groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not groq_api_key:
        raise HTTPException(
            status_code=503,
            detail="General AI chat is unavailable: GROQ_API_KEY is not configured.",
        )

    from fastapi.responses import StreamingResponse
    from groq import AsyncGroq

    messages = []
    for item in request.history:
        if not isinstance(item, dict):
            continue
        raw_role = item.get("role")
        raw_type = item.get("type")
        allowed_hist = ("user", "assistant")
        if raw_role is not None and (not isinstance(raw_role, str) or raw_role.strip().lower() not in allowed_hist):
            continue
        if raw_type is not None and (not isinstance(raw_type, str) or raw_type.strip().lower() not in allowed_hist):
            continue
        role_val = raw_role if raw_role is not None else raw_type
        if not isinstance(role_val, str):
            continue
        role = role_val.strip().lower()
        if role not in ("user", "assistant"):
            continue
        content = item.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": request.query})

    try:
        logger.info(f"Groq General AI Chat (Streaming): Executing {request.model}")
        client = AsyncGroq(api_key=groq_api_key)
        stream = await client.chat.completions.create(
            model=request.model,
            messages=messages,
            stream=True,
        )
    except Exception as e:
        logger.error(f"Groq general_chat initialization failed for model {request.model}: {e}")
        raise HTTPException(
            status_code=502,
            detail=(
                f"Chat model '{request.model}' is currently unavailable. "
                "Verify GROQ_API_KEY and ALLOWED_CHAT_MODELS."
            ),
        ) from None

    async def generate_response():
        try:
            async for chunk in stream:
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                content = getattr(delta, "content", None) if delta is not None else None
                if content:
                    yield content
        except Exception as e:
            logger.error(f"Groq streaming failed for model {request.model}: {e}")
            yield f"\n[Error: Model '{request.model}' response was interrupted.]"

    return StreamingResponse(generate_response(), media_type="text/plain")

if __name__ == "__main__":
    import uvicorn
    load_dotenv()
    validate_required_env()
    # Use 0.0.0.0 for Docker networking
    uvicorn.run(app, host="0.0.0.0", port=8000)
