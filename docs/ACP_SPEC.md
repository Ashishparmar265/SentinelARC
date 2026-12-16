# Agent Communication Protocol (ACP) Specification

> **Reference Implementation**: [`src/protocols/acp_schema.py`](../src/protocols/acp_schema.py) and [`src/message_bus/rabbitmq_bus.py`](../src/message_bus/rabbitmq_bus.py)

---

## 1. Overview

The **Agent Communication Protocol (ACP)** defines the Pydantic message envelope and payloads exchanged across RabbitMQ (`aio-pika`) between the FastAPI gateway (`async_main.py`) and the standalone agent worker processes (`python -m src.worker --agent <name>`).

1. **Validated Envelope:** Every message is validated via `ACPMessage` and serialized as JSON bytes.
2. **Task Correlation:** Workflow messages carry `task_id` inside `payload` / `task_data` so `AsyncOrchestratorAgent` tracks independent concurrent jobs without cross-talk.
3. **Exclusive Routing:** `ACPMessage.model_post_init` enforces that exactly one of `receiver_id` (direct) or `topic` (broadcast) is set.

---

## 2. Base Message Envelope & Types

```python
class ACPMessage(BaseModel):
    sender_id: str
    receiver_id: str | None = None
    topic: str | None = None
    msg_type: ACPMsgType
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: str | None = None
```

| `ACPMsgType` | Purpose | Typical Route |
|---|---|---|
| `TASK_ASSIGN` | Delegates work to a worker | Gateway / Orchestrator -> Agent |
| `STATUS_UPDATE` | Progress or error notification | Worker -> Orchestrator |
| `DATA_SUBMIT` | Completed stage artifact | Worker -> Orchestrator |
| `VALIDATION_REQUEST` | Targeted validation request schema | Agent -> Verification worker |
| `VALIDATION_RESPONSE` | Targeted validation result schema | Verification worker -> Requester |
| `LOG_BROADCAST` | Telemetry / audit event | Any Agent -> `logs` topic |

---

## 3. AMQP Topology (`RabbitMQBus`)

`RabbitMQBus` uses `aio_pika.connect_robust` with manual ACKs (`ack` on success, `nack(requeue=False)` on handler failure) and QoS prefetch (`RABBITMQ_PREFETCH_COUNT`, default `10`):

- **Direct Exchange (`sentinelarc.direct`, type `DIRECT`):** Binds durable queues named `agent.<agent_id>` with routing key `<agent_id>` (e.g. `agent.orchestrator`, `agent.search_agent`).
- **Topic Exchanges (`sentinelarc.topic.<topic>`, type `TOPIC`):** One topic exchange per ACP topic (e.g. `sentinelarc.topic.logs` bound to durable queue `agent.logger_agent.topic.logs`).
- **Dead-Letter Exchange & Queue (`sentinelarc.dlx` / `sentinelarc.dlq`):** All agent queues declare `x-dead-letter-exchange: sentinelarc.dlx` so repeatedly failing or rejected messages route to `sentinelarc.dlq`.
- **Automatic Reconnect:** Connection/publish retries use capped exponential backoff and replay registered subscriptions upon recovery.

---

## 4. Pipeline Message Sequence

```text
FastAPI (/research)     Orchestrator      SearchAgent      ExtractionAgent   SynthesisAgent   FactChecker (Grounding)   FileSaveAgent
   │                         │                 │                  │                 │                     │                  │
   ├─ start_research ───────►│                 │                  │                 │                     │                  │
   │                         ├─ web_search ───►│                  │                 │                     │                  │
   │                         │◄ search_results ┤                  │                 │                     │                  │
   │                         ├─ batch_extract ───────────────────►│                 │                     │                  │
   │                         │◄ extracted_content_batch ──────────┤                 │                     │                  │
   │                         ├─ synthesize_research ───────────────────────────────►│                     │                  │
   │                         │◄ synthesis_report ───────────────────────────────────┤                     │                  │
   │                         ├─ grounding_check ─────────────────────────────────────────────────────────►│                  │
   │                         │◄ grounding_results ────────────────────────────────────────────────────────┤                  │
   │                         ├─ save_file ──────────────────────────────────────────────────────────────────────────────────►│
   │                         │◄ file_save_result ────────────────────────────────────────────────────────────────────────────┤
```

All orchestrator workflow stages and intermediate payloads are persisted in the SQLite `workflows` table so individual worker restarts do not lose in-flight metadata.
