"""
RabbitMQ Message Bus (aio-pika)

Provides real asynchronous AMQP message routing for ACP messages using RabbitMQ via aio-pika:
- Direct exchange (`sentinelarc.direct`) with a durable queue per agent (`agent.<agent_id>`)
- Per-ACP-topic topic exchanges (`sentinelarc.topic.<topic>`) with durable subscriber queues
- Dead-letter exchange (`sentinelarc.dlx`) and dead-letter queue (`sentinelarc.dlq`)
- Manual acknowledgements (`ack` / `nack(requeue=False)`) and channel QoS prefetch
- Automatic reconnect with exponential backoff
"""

import asyncio
import inspect
import logging
import os
from typing import Any, Callable, Dict, Optional, Tuple

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from aio_pika.abc import AbstractIncomingMessage

from ..protocols.acp_schema import ACPMessage

logger = logging.getLogger(__name__)


class RabbitMQBus:
    """Asynchronous aio-pika message bus for ACP communication."""

    def __init__(
        self,
        rabbitmq_url: str,
        prefetch_count: Optional[int] = None,
        max_connection_attempts: int = 5,
        base_reconnect_delay: float = 1.0,
        max_reconnect_delay: float = 30.0,
    ):
        self.rabbitmq_url = rabbitmq_url
        if prefetch_count is None:
            try:
                prefetch_count = int(os.getenv("RABBITMQ_PREFETCH_COUNT", "10"))
            except ValueError:
                prefetch_count = 10
        self.prefetch_count = max(1, prefetch_count)
        self.max_connection_attempts = max(1, max_connection_attempts)
        self.base_reconnect_delay = max(0.0, base_reconnect_delay)
        self.max_reconnect_delay = max(self.base_reconnect_delay, max_reconnect_delay)

        self.connection: Optional[aio_pika.abc.AbstractRobustConnection] = None
        self.channel: Optional[aio_pika.abc.AbstractChannel] = None
        self.is_connected = False

        # Exchange & DLQ topology names
        self.direct_exchange_name = "sentinelarc.direct"
        self.topic_exchange_prefix = "sentinelarc.topic."
        self.dlx_exchange_name = "sentinelarc.dlx"
        self.dlq_queue_name = "sentinelarc.dlq"

        self._direct_exchange = None
        self._dlx_exchange = None
        self._dlq_queue = None
        self._topic_exchanges: Dict[str, Any] = {}

        # Registered subscriptions: preserved across reconnects
        self.agent_subscribers: Dict[str, Callable] = {}
        self.topic_subscribers: Dict[str, Dict[str, Callable]] = {}
        self._consumer_handles: Dict[str, Tuple[Any, str]] = {}

        self._connection_attempts = 0

    def topic_exchange_name(self, topic: str) -> str:
        """Return AMQP topic exchange name for a given ACP topic."""
        return f"{self.topic_exchange_prefix}{topic}"

    async def connect(self) -> bool:
        """Establish robust AMQP connection with exponential backoff and configure topology."""
        self._connection_attempts = 0
        for attempt in range(self.max_connection_attempts):
            self._connection_attempts = attempt + 1
            try:
                logger.info(
                    "Connecting to RabbitMQ (attempt %d/%d)...",
                    self._connection_attempts,
                    self.max_connection_attempts,
                )
                self.connection = await aio_pika.connect_robust(
                    self.rabbitmq_url,
                    reconnect_interval=max(1.0, self.base_reconnect_delay),
                )
                self.channel = await self.connection.channel()
                await self.channel.set_qos(prefetch_count=self.prefetch_count)
                await self._setup_topology()
                self.is_connected = True
                self._connection_attempts = 0
                await self._resubscribe_all()
                logger.info("Connected to RabbitMQ via aio-pika (prefetch=%d)", self.prefetch_count)
                return True
            except Exception as exc:
                self.is_connected = False
                logger.error(
                    "RabbitMQ connection attempt %d/%d failed: %s",
                    self._connection_attempts,
                    self.max_connection_attempts,
                    exc,
                )
                if attempt + 1 >= self.max_connection_attempts:
                    logger.error("Max RabbitMQ connection attempts reached; giving up.")
                    return False
                delay = min(
                    self.max_reconnect_delay,
                    self.base_reconnect_delay * (2**attempt),
                )
                await asyncio.sleep(delay)
        return False

    async def _setup_topology(self):
        """Declare DLX, DLQ, and direct exchange on the open channel."""
        if self.channel is None:
            raise RuntimeError("RabbitMQ channel not open")

        self._dlx_exchange = await self.channel.declare_exchange(
            self.dlx_exchange_name,
            ExchangeType.TOPIC,
            durable=True,
        )
        self._dlq_queue = await self.channel.declare_queue(
            self.dlq_queue_name,
            durable=True,
        )
        await self._dlq_queue.bind(self._dlx_exchange, routing_key="#")

        self._direct_exchange = await self.channel.declare_exchange(
            self.direct_exchange_name,
            ExchangeType.DIRECT,
            durable=True,
        )
        self._topic_exchanges.clear()

    async def _ensure_topic_exchange(self, topic: str):
        """Declare/cache a durable topic exchange specifically for `topic`."""
        if topic in self._topic_exchanges:
            return self._topic_exchanges[topic]
        if self.channel is None:
            raise RuntimeError("RabbitMQ channel not open")
        ex_name = self.topic_exchange_name(topic)
        exchange = await self.channel.declare_exchange(
            ex_name,
            ExchangeType.TOPIC,
            durable=True,
        )
        self._topic_exchanges[topic] = exchange
        return exchange

    async def _resubscribe_all(self):
        """Rebind and start consumers for any registered agent or topic subscriptions."""
        self._consumer_handles.clear()
        for agent_id, cb in list(self.agent_subscribers.items()):
            await self._bind_agent_consumer(agent_id, cb)
        for topic, subs in list(self.topic_subscribers.items()):
            for sub_id, cb in list(subs.items()):
                await self._bind_topic_consumer(topic, sub_id, cb)

    async def disconnect(self):
        """Cancel active consumers and close AMQP channel/connection gracefully."""
        for key, (queue, tag) in list(self._consumer_handles.items()):
            try:
                await queue.cancel(tag)
            except Exception as exc:
                logger.debug("Error cancelling consumer %s: %s", key, exc)
        self._consumer_handles.clear()

        if self.channel is not None:
            try:
                await self.channel.close()
            except Exception as exc:
                logger.debug("Error closing RabbitMQ channel: %s", exc)
            self.channel = None

        if self.connection is not None:
            try:
                await self.connection.close()
            except Exception as exc:
                logger.error("Error disconnecting RabbitMQ: %s", exc)
            self.connection = None

        self.is_connected = False
        logger.info("Disconnected from RabbitMQ")

    async def publish_message(self, message: ACPMessage):
        """Publish a persistent JSON-encoded ACPMessage to a direct agent or topic exchange."""
        if not self.is_connected or self.channel is None:
            raise RuntimeError("Not connected to RabbitMQ")

        body = message.model_dump_json().encode("utf-8")
        amqp_msg = Message(
            body=body,
            delivery_mode=DeliveryMode.PERSISTENT,
            content_type="application/json",
            headers={
                "sender_id": message.sender_id,
                "msg_type": message.msg_type.value,
            },
        )

        if message.receiver_id:
            if self._direct_exchange is None:
                self._direct_exchange = await self.channel.declare_exchange(
                    self.direct_exchange_name,
                    ExchangeType.DIRECT,
                    durable=True,
                )
            await self._direct_exchange.publish(amqp_msg, routing_key=message.receiver_id)
            logger.debug("Published direct message %s -> %s", message.msg_type.value, message.receiver_id)
        elif message.topic:
            topic_ex = await self._ensure_topic_exchange(message.topic)
            await topic_ex.publish(amqp_msg, routing_key=message.topic)
            logger.debug("Published topic message %s -> %s", message.msg_type.value, message.topic)
        else:
            raise ValueError("Message must have either receiver_id or topic")

    def _make_consumer_callback(self, callback: Callable, label: str):
        """Wrap an ACP callback with JSON validation and manual ack / DLQ nack."""

        async def _on_message(raw_message: AbstractIncomingMessage):
            try:
                payload_text = raw_message.body.decode("utf-8")
                acp_msg = ACPMessage.model_validate_json(payload_text)
                if inspect.iscoroutinefunction(callback):
                    await callback(acp_msg)
                else:
                    res = callback(acp_msg)
                    if inspect.isawaitable(res):
                        await res
                await raw_message.ack()
            except Exception as exc:
                logger.error(
                    "[RabbitMQBus:%s] Message handling failed, routing to DLQ: %s",
                    label,
                    exc,
                    exc_info=True,
                )
                try:
                    await raw_message.nack(requeue=False)
                except Exception as nack_exc:
                    logger.error("[RabbitMQBus:%s] Failed to nack message: %s", label, nack_exc)

        return _on_message

    async def _bind_agent_consumer(self, agent_id: str, callback: Callable):
        if self.channel is None:
            raise RuntimeError("RabbitMQ channel not open")
        queue_name = f"agent.{agent_id}"
        queue = await self.channel.declare_queue(
            queue_name,
            durable=True,
            arguments={
                "x-dead-letter-exchange": self.dlx_exchange_name,
                "x-dead-letter-routing-key": f"dlq.{agent_id}",
            },
        )
        await queue.bind(self._direct_exchange, routing_key=agent_id)
        consumer_tag = await queue.consume(
            self._make_consumer_callback(callback, f"agent:{agent_id}"),
            no_ack=False,
        )
        self._consumer_handles[f"agent:{agent_id}"] = (queue, consumer_tag)

    async def _bind_topic_consumer(self, topic: str, subscriber_id: str, callback: Callable):
        if self.channel is None:
            raise RuntimeError("RabbitMQ channel not open")
        topic_exchange = await self._ensure_topic_exchange(topic)
        queue_name = f"topic.{topic}.{subscriber_id}"
        queue = await self.channel.declare_queue(
            queue_name,
            durable=True,
            arguments={
                "x-dead-letter-exchange": self.dlx_exchange_name,
                "x-dead-letter-routing-key": f"dlq.topic.{topic}.{subscriber_id}",
            },
        )
        await queue.bind(topic_exchange, routing_key="#")
        consumer_tag = await queue.consume(
            self._make_consumer_callback(callback, f"topic:{topic}:{subscriber_id}"),
            no_ack=False,
        )
        self._consumer_handles[f"topic:{topic}:{subscriber_id}"] = (queue, consumer_tag)

    async def subscribe_agent(self, agent_id: str, callback: Callable):
        """Subscribe an agent to its durable direct queue with manual acks."""
        if not self.is_connected:
            raise RuntimeError("Not connected to RabbitMQ")
        self.agent_subscribers[agent_id] = callback
        await self._bind_agent_consumer(agent_id, callback)
        logger.info("Agent '%s' subscribed on durable queue 'agent.%s'", agent_id, agent_id)

    async def subscribe_topic(
        self,
        topic: str,
        callback: Callable,
        subscriber_id: Optional[str] = None,
    ):
        """Subscribe to a dedicated ACP topic exchange via a durable queue."""
        if not self.is_connected:
            raise RuntimeError("Not connected to RabbitMQ")
        sub_key = subscriber_id or f"sub_{id(callback)}"
        self.topic_subscribers.setdefault(topic, {})[sub_key] = callback
        await self._bind_topic_consumer(topic, sub_key, callback)
        logger.info("Subscribed '%s' to topic exchange '%s'", sub_key, self.topic_exchange_name(topic))

    async def unsubscribe_agent(self, agent_id: str):
        """Cancel direct agent queue consumer."""
        self.agent_subscribers.pop(agent_id, None)
        handle = self._consumer_handles.pop(f"agent:{agent_id}", None)
        if handle:
            queue, tag = handle
            try:
                await queue.cancel(tag)
            except Exception:
                pass
        logger.info("Agent '%s' unsubscribed", agent_id)

    async def unsubscribe_topic(
        self,
        topic: str,
        callback: Optional[Callable] = None,
        subscriber_id: Optional[str] = None,
    ):
        """Cancel topic queue consumer(s)."""
        subs = self.topic_subscribers.get(topic)
        if not subs:
            return
        to_remove = []
        for sub_key, cb in subs.items():
            if (subscriber_id and sub_key == subscriber_id) or (callback is not None and cb is callback):
                to_remove.append(sub_key)
        for sub_key in to_remove:
            subs.pop(sub_key, None)
            handle = self._consumer_handles.pop(f"topic:{topic}:{sub_key}", None)
            if handle:
                queue, tag = handle
                try:
                    await queue.cancel(tag)
                except Exception:
                    pass
        if not subs:
            self.topic_subscribers.pop(topic, None)

    def get_connection_status(self) -> Dict[str, Any]:
        """Return connection status and subscription metrics."""
        return {
            "connected": self.is_connected,
            "connection_attempts": self._connection_attempts,
            "prefetch_count": self.prefetch_count,
            "agent_subscribers": len(self.agent_subscribers),
            "topic_subscribers": sum(len(subs) for subs in self.topic_subscribers.values()),
            "url": self.rabbitmq_url,
        }
