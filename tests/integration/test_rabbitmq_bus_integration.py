"""Integration tests for RabbitMQBus against a real RabbitMQ server."""

import asyncio
import os
import pytest

import aio_pika

from src.message_bus.rabbitmq_bus import RabbitMQBus
from src.protocols.acp_schema import ACPMessage, ACPMsgType, LogBroadcastPayload, TaskAssignPayload

pytestmark = [pytest.mark.integration]


async def test_real_rabbitmq_direct_topic_and_dlq_routing():
    rabbitmq_url = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
    publisher = RabbitMQBus(rabbitmq_url, prefetch_count=5)
    consumer = RabbitMQBus(rabbitmq_url, prefetch_count=5)

    assert await publisher.connect() is True
    assert await consumer.connect() is True

    try:
        direct_got = asyncio.Event()
        received_direct = []

        async def _on_direct(msg: ACPMessage):
            received_direct.append(msg)
            direct_got.set()

        await consumer.subscribe_agent("it_worker", _on_direct)

        topic_got = asyncio.Event()
        received_topic = []

        async def _on_topic(msg: ACPMessage):
            received_topic.append(msg)
            topic_got.set()

        await consumer.subscribe_topic("it_logs", _on_topic, subscriber_id="it_logger")

        await publisher.publish_message(
            ACPMessage(
                sender_id="it_orch",
                receiver_id="it_worker",
                msg_type=ACPMsgType.TASK_ASSIGN,
                payload=TaskAssignPayload(task_type="ping", task_data={"v": 1}).model_dump(),
            )
        )
        await publisher.publish_message(
            ACPMessage(
                sender_id="it_orch",
                topic="it_logs",
                msg_type=ACPMsgType.LOG_BROADCAST,
                payload=LogBroadcastPayload(level="INFO", message="hello topic").model_dump(),
            )
        )

        await asyncio.wait_for(direct_got.wait(), timeout=10.0)
        await asyncio.wait_for(topic_got.wait(), timeout=10.0)
        assert received_direct[0].payload["task_data"]["v"] == 1
        assert received_topic[0].payload["message"] == "hello topic"

        # Verify failed handler dead-letters to sentinelarc.dlq via nack(requeue=False)
        fail_seen = asyncio.Event()

        async def _always_fail(msg: ACPMessage):
            fail_seen.set()
            raise RuntimeError("boom -> dlq")

        await consumer.subscribe_agent("it_dlq_target", _always_fail)
        await publisher.publish_message(
            ACPMessage(
                sender_id="it_orch",
                receiver_id="it_dlq_target",
                msg_type=ACPMsgType.TASK_ASSIGN,
                payload=TaskAssignPayload(task_type="bad", task_data={"dlq": True}).model_dump(),
            )
        )
        await asyncio.wait_for(fail_seen.wait(), timeout=10.0)
        await asyncio.sleep(0.3)

        # Inspect DLQ directly with aio_pika
        conn = await aio_pika.connect_robust(rabbitmq_url)
        try:
            ch = await conn.channel()
            dlq = await ch.declare_queue("sentinelarc.dlq", durable=True)
            dlq_msg = await dlq.get(timeout=5, fail=False)
            assert dlq_msg is not None
            await dlq_msg.ack()
        finally:
            await conn.close()
    finally:
        await consumer.disconnect()
        await publisher.disconnect()
