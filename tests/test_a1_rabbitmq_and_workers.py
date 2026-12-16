"""Tests for A1 (Path A): real aio-pika RabbitMQBus, src.worker entrypoint, and SQLite orchestrator continuity."""

import asyncio
from unittest.mock import AsyncMock

import aio_pika
import pytest
from fastapi.testclient import TestClient

import async_main
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.database import SessionLocal, Workflow
from src.message_bus.rabbitmq_bus import RabbitMQBus
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload
from src.worker import AGENT_CLASSES, build_agent, parse_args, run_worker
from tests.conftest import FakeMessageBus


class _FakeIncoming:
    def __init__(self, body: bytes):
        self.body = body
        self.acked = False
        self.nacked = False
        self.nack_requeue = None

    async def ack(self):
        self.acked = True

    async def nack(self, requeue: bool = False):
        self.nacked = True
        self.nack_requeue = requeue


class _FakeQueue:
    def __init__(self, name: str, durable: bool, arguments=None):
        self.name = name
        self.durable = durable
        self.arguments = arguments or {}
        self.bindings = []
        self.consumers = []
        self.cancelled_tags = []

    async def bind(self, exchange, routing_key: str = ""):
        self.bindings.append((exchange.name, routing_key))

    async def consume(self, callback, no_ack: bool = False):
        tag = f"ctag-{self.name}-{len(self.consumers)}"
        self.consumers.append((callback, no_ack, tag))
        return tag

    async def cancel(self, tag: str):
        self.cancelled_tags.append(tag)


class _FakeExchange:
    def __init__(self, name: str, exchange_type, durable: bool):
        self.name = name
        self.exchange_type = exchange_type
        self.durable = durable
        self.published = []

    async def publish(self, message, routing_key: str = ""):
        self.published.append((message, routing_key))


class _FakeChannel:
    def __init__(self):
        self.prefetch = None
        self.exchanges = {}
        self.queues = {}
        self.closed = False

    async def set_qos(self, prefetch_count: int = 0):
        self.prefetch = prefetch_count

    async def declare_exchange(self, name: str, exchange_type, durable: bool = True):
        ex = _FakeExchange(name, exchange_type, durable)
        self.exchanges[name] = ex
        return ex

    async def declare_queue(self, name: str, durable: bool = True, arguments=None):
        q = _FakeQueue(name, durable, arguments)
        self.queues[name] = q
        return q

    async def close(self):
        self.closed = True


class _FakeConnection:
    def __init__(self):
        self.channels = []
        self.closed = False

    async def channel(self):
        ch = _FakeChannel()
        self.channels.append(ch)
        return ch

    async def close(self):
        self.closed = True


async def test_rabbitmq_bus_topology_acks_dlq_prefetch_and_topic_exchanges(monkeypatch):
    fake_conn = _FakeConnection()
    monkeypatch.setattr(aio_pika, "connect_robust", AsyncMock(return_value=fake_conn))

    bus = RabbitMQBus("amqp://user:pass@localhost:5672/", prefetch_count=7, base_reconnect_delay=0.0)
    assert await bus.connect() is True

    ch = fake_conn.channels[0]
    assert ch.prefetch == 7
    assert "sentinelarc.dlx" in ch.exchanges
    assert "sentinelarc.dlq" in ch.queues
    assert ch.queues["sentinelarc.dlq"].durable is True
    assert ("sentinelarc.dlx", "#") in ch.queues["sentinelarc.dlq"].bindings

    # Subscribe agent -> durable queue with DLX + manual acks (no_ack=False)
    received = []

    async def _agent_cb(msg: ACPMessage):
        received.append(msg)

    await bus.subscribe_agent("search_agent", _agent_cb)
    q_agent = ch.queues["agent.search_agent"]
    assert q_agent.durable is True
    assert q_agent.arguments["x-dead-letter-exchange"] == "sentinelarc.dlx"
    assert ("sentinelarc.direct", "search_agent") in q_agent.bindings
    consumer_cb, no_ack, _ = q_agent.consumers[0]
    assert no_ack is False

    # Valid message -> acked
    acp = ACPMessage(
        sender_id="orchestrator",
        receiver_id="search_agent",
        msg_type=ACPMsgType.TASK_ASSIGN,
        payload={"task_type": "web_search", "task_data": {"query": "q"}},
    )
    inc_ok = _FakeIncoming(acp.model_dump_json().encode("utf-8"))
    await consumer_cb(inc_ok)
    assert inc_ok.acked is True
    assert inc_ok.nacked is False
    assert len(received) == 1

    # Invalid message -> nack(requeue=False) -> DLQ
    inc_bad = _FakeIncoming(b"{not valid acp json")
    await consumer_cb(inc_bad)
    assert inc_bad.acked is False
    assert inc_bad.nacked is True
    assert inc_bad.nack_requeue is False

    # Topic exchange per ACP topic
    topic_msgs = []
    await bus.subscribe_topic("logs", lambda m: topic_msgs.append(m), subscriber_id="logger_agent")
    assert "sentinelarc.topic.logs" in ch.exchanges
    assert ch.exchanges["sentinelarc.topic.logs"].exchange_type == aio_pika.ExchangeType.TOPIC
    assert "topic.logs.logger_agent" in ch.queues
    assert ch.queues["topic.logs.logger_agent"].durable is True

    # Publish direct & topic persistent messages
    await bus.publish_message(acp)
    assert len(ch.exchanges["sentinelarc.direct"].published) == 1
    pub_msg, rk = ch.exchanges["sentinelarc.direct"].published[0]
    assert rk == "search_agent"
    assert pub_msg.delivery_mode == aio_pika.DeliveryMode.PERSISTENT

    log_msg = ACPMessage(
        sender_id="orchestrator",
        topic="logs",
        msg_type=ACPMsgType.LOG_BROADCAST,
        payload={"level": "INFO", "message": "hello"},
    )
    await bus.publish_message(log_msg)
    assert len(ch.exchanges["sentinelarc.topic.logs"].published) == 1

    await bus.disconnect()
    assert fake_conn.closed is True
    assert bus.is_connected is False


async def test_rabbitmq_bus_reconnect_with_exponential_backoff(monkeypatch):
    attempts = 0
    sleep_delays = []
    fake_conn = _FakeConnection()

    async def _flaky_connect(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ConnectionError("broker starting")
        return fake_conn

    async def _fake_sleep(delay):
        sleep_delays.append(delay)

    monkeypatch.setattr(aio_pika, "connect_robust", _flaky_connect)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    bus = RabbitMQBus(
        "amqp://user:pass@localhost:5672/",
        max_connection_attempts=4,
        base_reconnect_delay=0.5,
        max_reconnect_delay=5.0,
    )
    assert await bus.connect() is True
    assert attempts == 3
    assert sleep_delays == [0.5, 1.0]


def test_worker_cli_and_agent_factory():
    assert set(AGENT_CLASSES.keys()) == {
        "orchestrator",
        "search_agent",
        "extraction_agent",
        "fact_checker_agent",
        "synthesis_agent",
        "file_save_agent",
        "logger_agent",
    }
    bus = FakeMessageBus()
    for name in AGENT_CLASSES:
        ag = build_agent(name, bus)
        assert ag.agent_id == name
        args = parse_args(["--agent", name])
        assert args.agent == name

    with pytest.raises(ValueError, match="Unknown agent"):
        build_agent("nonexistent", bus)


async def test_run_worker_lifecycle(monkeypatch, temp_db):
    fake_conn = _FakeConnection()
    monkeypatch.setenv("RABBITMQ_URL", "amqp://u:p@localhost:5672/")
    monkeypatch.setenv("METRICS_ENABLED", "false")
    monkeypatch.setattr(aio_pika, "connect_robust", AsyncMock(return_value=fake_conn))

    stop_event = asyncio.Event()

    async def _trigger_stop():
        await asyncio.sleep(0.02)
        stop_event.set()

    stopper = asyncio.create_task(_trigger_stop())
    await run_worker("logger_agent", stop_event=stop_event)
    await stopper
    ch = fake_conn.channels[0]
    assert "agent.logger_agent" in ch.queues
    assert "topic.logs.logger_agent" in ch.queues
    assert fake_conn.closed is True


async def test_orchestrator_state_lives_in_sqlite_across_worker_restarts(temp_db):
    bus1 = FakeMessageBus(auto_dispatch=False)
    orch1 = AsyncOrchestratorAgent("orchestrator", bus1, {})
    await orch1.start_research("distributed consensus", user_id=5, task_id="t_restart_1")

    await orch1.handle_message(
        ACPMessage(
            sender_id="search_agent",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.DATA_SUBMIT,
            payload=DataSubmitPayload(
                data_type="search_results",
                data={
                    "results": [{"title": "Paxos Paper", "url": "https://example.org/paxos", "abstract": "Consensus"}]
                },
                task_id="t_restart_1",
            ).model_dump(),
        )
    )
    await orch1.stop()

    # Simulate fresh restarted orchestrator process with empty in-memory dict
    bus2 = FakeMessageBus(auto_dispatch=False)
    orch2 = AsyncOrchestratorAgent("orchestrator", bus2, {})
    assert orch2.active_workflows == {}
    await orch2.start()
    try:
        # Continuing with extracted_content_batch must reload query, user_id, search_results from SQLite
        await orch2.handle_message(
            ACPMessage(
                sender_id="extraction_agent",
                receiver_id="orchestrator",
                msg_type=ACPMsgType.DATA_SUBMIT,
                payload=DataSubmitPayload(
                    data_type="extracted_content_batch",
                    data={
                        "items": [{"title": "Paxos Paper", "url": "https://example.org/paxos", "content": "Full text"}]
                    },
                    task_id="t_restart_1",
                ).model_dump(),
            )
        )
        synth_msgs = bus2.messages_to("synthesis_agent")
        assert len(synth_msgs) == 1
        assert synth_msgs[0].payload["task_data"]["query"] == "distributed consensus"
        assert len(synth_msgs[0].payload["task_data"]["search_results"]) == 1

        db = SessionLocal()
        row = db.query(Workflow).filter_by(task_id="t_restart_1").first()
        db.close()
        assert row.stage == "synthesis"
        assert row.status == "in_progress"
    finally:
        await orch2.stop()


def test_api_gateway_dispatches_research_over_rabbitmq_bus(monkeypatch, fake_bus, temp_db):
    monkeypatch.setenv("INTERNAL_API_KEY", "gw-secret")
    monkeypatch.setitem(async_main.state, "orchestrator", None)
    monkeypatch.setitem(async_main.state, "message_bus", fake_bus)
    monkeypatch.setitem(async_main.state, "initialized", True)

    client = TestClient(async_main.app)
    resp = client.post(
        "/research",
        json={"query": "amqp workers", "user_id": 11, "task_id": "t_gw_1"},
        headers={"X-Internal-Key": "gw-secret"},
    )
    assert resp.status_code == 200
    assert resp.json()["task_id"] == "t_gw_1"

    msgs = fake_bus.messages_to("orchestrator")
    assert len(msgs) == 1
    assert msgs[0].payload["task_type"] == "start_research"
    assert msgs[0].payload["task_data"]["query"] == "amqp workers"

    db = SessionLocal()
    row = db.query(Workflow).filter_by(task_id="t_gw_1").first()
    db.close()
    assert row is not None
    assert row.status == "in_progress"
    assert row.stage == "search"
