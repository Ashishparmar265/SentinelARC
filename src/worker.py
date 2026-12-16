"""
Standalone Worker Entrypoint for SentinelARC Agents.

Run each agent as its own process connected to RabbitMQ via aio-pika:
    python -m src.worker --agent orchestrator
    python -m src.worker --agent search_agent
    ...
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from typing import Dict, Optional, Type

from dotenv import load_dotenv

from .agents.async_base_agent import AsyncBaseAgent, start_metrics_server
from .agents.async_extraction_agent import AsyncExtractionAgent
from .agents.async_fact_checker_agent import AsyncFactCheckerAgent
from .agents.async_file_save_agent import AsyncFileSaveAgent
from .agents.async_logger_agent import AsyncLoggerAgent
from .agents.async_orchestrator import AsyncOrchestratorAgent
from .agents.async_search_agent import AsyncSearchAgent
from .agents.async_synthesis_agent import AsyncSynthesisAgent
from .database import init_db
from .message_bus.rabbitmq_bus import RabbitMQBus

logger = logging.getLogger(__name__)

AGENT_CLASSES: Dict[str, Type[AsyncBaseAgent]] = {
    "orchestrator": AsyncOrchestratorAgent,
    "search_agent": AsyncSearchAgent,
    "extraction_agent": AsyncExtractionAgent,
    "fact_checker_agent": AsyncFactCheckerAgent,
    "synthesis_agent": AsyncSynthesisAgent,
    "file_save_agent": AsyncFileSaveAgent,
    "logger_agent": AsyncLoggerAgent,
}


def build_agent(agent_name: str, message_bus) -> AsyncBaseAgent:
    """Instantiate a single agent by its canonical ACP agent ID."""
    cls = AGENT_CLASSES.get(agent_name)
    if cls is None:
        valid = ", ".join(sorted(AGENT_CLASSES.keys()))
        raise ValueError(f"Unknown agent {agent_name!r}. Valid agents: {valid}")
    return cls(agent_name, message_bus)


async def run_worker(agent_name: str, stop_event: Optional[asyncio.Event] = None) -> None:
    """Connect to RabbitMQ, start the requested agent worker, and run until stopped."""
    load_dotenv()
    init_db()

    rabbitmq_url = os.getenv("RABBITMQ_URL", "").strip()
    if not rabbitmq_url:
        raise RuntimeError("RABBITMQ_URL environment variable must be set to start worker.")

    bus = RabbitMQBus(rabbitmq_url)
    connected = await bus.connect()
    if not connected:
        raise RuntimeError(f"Worker '{agent_name}' failed to connect to RabbitMQ.")

    agent = build_agent(agent_name, bus)
    metrics_task: Optional[asyncio.Task] = None

    if stop_event is None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    try:
        await agent.start()
        if os.getenv("METRICS_ENABLED", "false").lower() == "true":
            try:
                metrics_port = int(os.getenv("METRICS_PORT", "9090"))
            except ValueError:
                metrics_port = 9090
            metrics_task = asyncio.create_task(start_metrics_server(metrics_port))

        logger.info("Worker '%s' running and consuming RabbitMQ queue 'agent.%s'", agent_name, agent_name)
        await stop_event.wait()
    finally:
        if metrics_task is not None and not metrics_task.done():
            metrics_task.cancel()
            await asyncio.gather(metrics_task, return_exceptions=True)
        await agent.stop()
        await bus.disconnect()
        logger.info("Worker '%s' shut down cleanly.", agent_name)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a standalone SentinelARC agent worker.")
    parser.add_argument(
        "--agent",
        required=True,
        choices=sorted(AGENT_CLASSES.keys()),
        help="Agent ID to run as a worker process",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    args = parse_args(argv)
    try:
        asyncio.run(run_worker(args.agent))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.error("Worker '%s' terminated with error: %s", args.agent, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
