"""
End-to-end pipeline over a real RabbitMQ broker.

All seven agents run with their OWN RabbitMQBus connection (as the separate worker containers do), and the
research request enters exactly as the API gateway sends it: a workflow row in SQLite plus a TASK_ASSIGN
message published to the orchestrator's durable queue. Only the external services (Groq and the scholarly
HTTP APIs) are mocked, so this exercises the real AMQP routing, acks, the SQLite workflow state machine, the
grounding check and the report write.

Run it against a throwaway broker that no live SentinelARC workers are consuming from, e.g.:
    docker run -d --rm --name it-rabbit -p 5679:5672 rabbitmq:3-management
    RABBITMQ_URL=amqp://guest:guest@localhost:5679/ pytest -m integration tests/integration
"""

import asyncio
import os
import time
from pathlib import Path

import pytest

from async_main import register_workflow_in_db
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.agents.async_logger_agent import AsyncLoggerAgent
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent
from src.database import Report, SessionLocal, Workflow
from src.message_bus.rabbitmq_bus import RabbitMQBus
from src.protocols.acp_schema import ACPMessage, ACPMsgType, TaskAssignPayload

pytestmark = [pytest.mark.integration]

AGENT_CLASSES = [
    ("orchestrator", AsyncOrchestratorAgent),
    ("search_agent", AsyncSearchAgent),
    ("extraction_agent", AsyncExtractionAgent),
    ("fact_checker_agent", AsyncFactCheckerAgent),
    ("synthesis_agent", AsyncSynthesisAgent),
    ("file_save_agent", AsyncFileSaveAgent),
    ("logger_agent", AsyncLoggerAgent),
]
TERMINAL = {"completed", "failed", "timed_out", "cancelled"}


async def _purge_agent_queues(url: str) -> None:
    """Drop leftovers from earlier runs so a stale message cannot satisfy this test."""
    import aio_pika

    conn = None
    for attempt in range(10):  # the broker's AMQP listener can lag behind its health check
        try:
            conn = await aio_pika.connect_robust(url)
            break
        except Exception:
            if attempt == 9:
                raise
            await asyncio.sleep(2)
    try:
        channel = await conn.channel()
        for agent_id, _ in AGENT_CLASSES:
            try:
                queue = await channel.get_queue(f"agent.{agent_id}", ensure=True)
                await queue.purge()
            except Exception:
                channel = await conn.channel()
    finally:
        await conn.close()


async def test_research_request_flows_through_all_workers_over_rabbitmq(tmp_path, monkeypatch, mock_groq, mock_http):
    rabbitmq_url = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path / "output"))

    mock_groq.queue_responses([
        "QUERY: transformers",
        "[0]",
        (
            "## 1. 📌 Executive Summary & Key Takeaways\nSummary.\n\n"
            "## 2. 🏆 Landmark Papers & Core Foundations\n"
            "Foundational empirical evaluation achieves 95.4% accuracy on benchmarks "
            "[Foundational Study on Empirical Evaluation](https://example.org/paper1.pdf).\n\n"
            "## 3. 📊 Methods Comparison & Proven Benchmarks\nComparison.\n\n"
            "## 4. ⚖️ Key Debates, Trade-Offs & Disagreements\nDebates.\n\n"
            "## 5. 🚀 Future Directions & Real-World Challenges\nFuture."
        ),
        "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.92\nNUMERICAL_MATCH: True\n"
        "GROUNDING_QUOTE: 95.4% accuracy\nREASONING: Grounded.",
    ])

    await _purge_agent_queues(rabbitmq_url)

    buses: list[RabbitMQBus] = []
    agents = []
    gateway = RabbitMQBus(rabbitmq_url)
    try:
        assert await gateway.connect() is True
        for agent_id, cls in AGENT_CLASSES:
            bus = RabbitMQBus(rabbitmq_url)
            assert await bus.connect() is True, f"{agent_id} could not connect"
            buses.append(bus)
            agent = cls(agent_id, bus, {})
            await agent.start()
            agents.append(agent)

        # Exactly what POST /research does in distributed-worker mode.
        task_id = register_workflow_in_db("transformer benchmarks", 1, "t_it_rabbit_e2e")
        await gateway.publish_message(
            ACPMessage(
                sender_id="api_gateway",
                receiver_id="orchestrator",
                msg_type=ACPMsgType.TASK_ASSIGN,
                payload=TaskAssignPayload(
                    task_type="start_research",
                    task_data={"query": "transformer benchmarks", "user_id": 1, "task_id": task_id},
                    priority=1,
                ).model_dump(),
            )
        )

        deadline = time.monotonic() + 60
        wf = None
        while time.monotonic() < deadline:
            db = SessionLocal()
            try:
                wf = db.query(Workflow).filter_by(task_id=task_id).first()
                status = wf.status if wf else None
            finally:
                db.close()
            if status in TERMINAL:
                break
            await asyncio.sleep(0.25)

        assert wf is not None
        assert wf.status == "completed", f"workflow ended as {wf.status!r} at stage {wf.stage!r}: {wf.error}"

        db = SessionLocal()
        try:
            report = db.query(Report).filter_by(user_id=1).first()
        finally:
            db.close()
        assert report is not None
        text = Path(report.file_path).read_text(encoding="utf-8")
        assert "Report Grounding Check" in text
        assert "This is extracted content from" not in text
    finally:
        for agent in agents:
            await agent.stop()
        for bus in buses:
            await bus.disconnect()
        await gateway.disconnect()
