"""
Async Base Agent

Asynchronous base class for all agents in the SentinelARC system.
Provides async message handling and RabbitMQ integration.
"""

import asyncio
import logging
import os
from abc import ABC, abstractmethod
from typing import Any

# Prometheus monitoring
try:
    from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest, start_http_server
    HAS_PROMETHEUS = True
except ImportError:
    HAS_PROMETHEUS = False
    class DummyMetric:
        def labels(self, *args, **kwargs):
            return self
        def inc(self, *args, **kwargs):
            pass
    def Counter(*args, **kwargs):
        return DummyMetric()
    start_http_server = None
    def generate_latest():
        return b"# HELP metrics not available\n"
    CONTENT_TYPE_LATEST = "text/plain"
from fastapi import FastAPI, Response

from ..message_bus.rabbitmq_bus import RabbitMQBus
from ..protocols.acp_schema import ACPMessage, ACPMsgType

logger = logging.getLogger(__name__)

REPO_URL = "https://github.com/Ashishparmar265/SentinelARC"


def get_contact_email() -> str:
    """Return configured CONTACT_EMAIL for scholarly API polite pools, or empty string."""
    return os.getenv("CONTACT_EMAIL", "").strip()


def get_scholarly_user_agent() -> str:
    """Return polite User-Agent with optional CONTACT_EMAIL."""
    email = get_contact_email()
    if email:
        return f"SentinelARC/2.0 (+{REPO_URL}; mailto:{email})"
    return f"SentinelARC/2.0 (+{REPO_URL})"

# Prometheus metrics
TASKS_PROCESSED = Counter(
    'synapse_agent_tasks_processed',
    'Number of tasks processed by agents',
    ['agent_class', 'task_type']
)


class AsyncBaseAgent(ABC):
    """
    Abstract base class for asynchronous agents.

    Provides:
    - Async message handling via RabbitMQ
    - Graceful lifecycle management
    - Error handling and recovery
    """

    def __init__(self, agent_id: str, message_bus: RabbitMQBus, mcp_servers: dict[str, str] | None = None):
        """
        Initialize the async base agent.

        Args:
            agent_id: Unique identifier for this agent
            message_bus: RabbitMQ message bus for communication
            mcp_servers: Legacy optional mapping (unused)
        """
        self.agent_id = agent_id
        self.message_bus = message_bus
        self.mcp_servers = mcp_servers or {}

        # Agent state
        self.running = False
        self.tasks: list[asyncio.Task] = []

        logger.info(f"[{self.agent_id}] Async agent initialized")

    async def start(self):
        """Start the agent and register message subscriptions."""
        try:
            self.running = True

            # Subscribe to direct messages
            await self.message_bus.subscribe_agent(self.agent_id, self._dispatch_message)

            # Subscribe to topics if agent supports it
            if hasattr(self, 'subscribed_topics'):
                for topic in self.subscribed_topics:
                    try:
                        await self.message_bus.subscribe_topic(
                            topic, self._dispatch_message, subscriber_id=self.agent_id
                        )
                    except TypeError:
                        await self.message_bus.subscribe_topic(topic, self._dispatch_message)

            # Start agent main loop
            loop_task = asyncio.create_task(self._agent_loop())
            self.tasks.append(loop_task)

            logger.info(f"[{self.agent_id}] Agent started successfully")

        except Exception as e:
            logger.error(f"[{self.agent_id}] Failed to start agent: {e}")
            await self.stop()
            raise

    async def stop(self):
        """Gracefully stop the agent."""
        self.running = False

        # Cancel all tasks
        for task in self.tasks:
            if not task.done():
                task.cancel()

        # Wait for tasks to complete
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

        # Unsubscribe from messages
        try:
            await self.message_bus.unsubscribe_agent(self.agent_id)
        except Exception as e:
            logger.warning(f"[{self.agent_id}] Error unsubscribing: {e}")

        logger.info(f"[{self.agent_id}] Agent stopped")

    async def _agent_loop(self):
        """Main agent processing loop."""
        while self.running:
            try:
                await self.periodic_task()
                await asyncio.sleep(1.0)  # 1 second interval
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[{self.agent_id}] Error in agent loop: {e}")
                await asyncio.sleep(5.0)  # Back off on error

    async def _dispatch_message(self, message: ACPMessage):
        """
        Bus entry point: count the message for Prometheus, then hand it to the agent.

        Counting here (not in handle_message) matters because every agent overrides handle_message.
        """
        task_type = message.msg_type.value if hasattr(message.msg_type, "value") else str(message.msg_type)
        TASKS_PROCESSED.labels(agent_class=self.__class__.__name__, task_type=task_type).inc()
        await self.handle_message(message)

    @abstractmethod
    async def handle_message(self, message: ACPMessage):
        """
        Handle incoming ACP messages.

        Args:
            message: Incoming ACP message to process
        """

    async def periodic_task(self):  # noqa: B027 - optional periodic hook for subclasses
        """
        Override for periodic agent tasks.
        Called every second while agent is running.
        """
        return None

    async def send_message(self, message: ACPMessage):
        """
        Send ACP message via message bus.

        Args:
            message: ACP message to send
        """
        try:
            await self.message_bus.publish_message(message)
            logger.debug(f"[{self.agent_id}] Sent message: {message.msg_type.value}")
        except Exception as e:
            logger.error(f"[{self.agent_id}] Failed to send message: {e}")
            raise

    def create_message(self, receiver_id: str = None, topic: str = None,
                      msg_type: ACPMsgType = None, payload: dict = None) -> ACPMessage:
        """
        Create an ACP message with sender ID populated.

        Args:
            receiver_id: Target agent ID for direct messages
            topic: Topic name for broadcast messages
            msg_type: Type of message
            payload: Message payload

        Returns:
            Constructed ACP message
        """
        return ACPMessage(
            sender_id=self.agent_id,
            receiver_id=receiver_id,
            topic=topic,
            msg_type=msg_type,
            payload=payload or {}
        )

    def get_status(self) -> dict[str, Any]:
        """Get current agent status."""
        return {
            "agent_id": self.agent_id,
            "running": self.running,
            "active_tasks": len([t for t in self.tasks if not t.done()]),
        }


class TopicSubscriberMixin:
    """
    Mixin for agents that subscribe to topic broadcasts.
    """

    def __init__(self, subscribed_topics: list[str] = None):
        """
        Initialize topic subscriber.

        Args:
            subscribed_topics: List of topics to subscribe to
        """
        self.subscribed_topics = subscribed_topics or []


def generate_task_id() -> str:
    """Generate a unique task ID."""
    import uuid
    return str(uuid.uuid4())[:8]


async def start_metrics_server(port: int = 9090):
    """
    Start a FastAPI metrics server for Prometheus.

    Args:
        port: Port to serve metrics on
    """
    if not os.getenv("METRICS_ENABLED", "false").lower() == "true":
        logger.info("Metrics disabled, skipping metrics server")
        return

    app = FastAPI(title="Agent Metrics Server")

    @app.get("/metrics", response_class=Response)
    async def metrics():
        """Prometheus metrics endpoint."""
        return Response(
            content=generate_latest(),
            media_type=CONTENT_TYPE_LATEST
        )

    @app.get("/health")
    async def health():
        """Health check for metrics server."""
        return {"status": "healthy", "service": "metrics-server"}

    import uvicorn
    # Defaults to loopback; compose sets METRICS_HOST=0.0.0.0 so Prometheus can scrape over the internal network
    # (port 9090 is never published to the host).
    metrics_host = os.getenv("METRICS_HOST", "127.0.0.1")
    config = uvicorn.Config(app, host=metrics_host, port=port, log_level="info")
    server = uvicorn.Server(config)

    logger.info(f"Starting metrics server on port {port}")
    await server.serve()
