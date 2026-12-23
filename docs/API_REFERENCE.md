# SentinelARC API & Protocols Reference

This document describes the FastAPI REST endpoints, Agent Communication Protocol (ACP) schemas, RabbitMQ topology (`aio-pika`), and SQLite database schema (`src/database.py`).

---

## 1. REST API Endpoints (`async_main.py` :8000)

*Authentication:* `/research` and `/general_chat` require header `X-Internal-Key` matching `INTERNAL_API_KEY` (verified via `secrets.compare_digest`). `/health` is unauthenticated.

### 1.1 Health Check (`GET /health`)
```json
{
  "status": "healthy",
  "mode": "distributed-workers",
  "bus_connected": true,
  "agents_active": 0,
  "orchestrator_ready": true
}
```
(`mode` reports `"in-process"` when `RUN_IN_PROCESS_AGENTS=true`.)

### 1.2 Start Research Workflow (`POST /research`)
Enforces `X-Internal-Key`, validates `ResearchRequest` (`query`: 1..1000 chars, non-empty after strip), checks per-user and global concurrency/rate limits (`HTTP 429` if exceeded), persists a `Workflow` row in SQLite, and publishes `start_research` via RabbitMQ.

* **Request Body:**
  ```json
  {
    "query": "Quantization-Aware Training for Edge Devices",
    "user_id": 1,
    "task_id": "qat_edge_001"
  }
  ```
* **Response (`200`):**
  ```json
  {
    "status": "task_received",
    "task_id": "qat_edge_001",
    "query": "Quantization-Aware Training for Edge Devices"
  }
  ```

### 1.3 General AI Chat Streaming (`POST /general_chat`)
Streams responses from Groq (`AsyncGroq`) for models listed in `ALLOWED_CHAT_MODELS` (`HTTP 400` if disallowed, `503` if `GROQ_API_KEY` is missing, `502` if Groq stream creation fails). Only history items with role/type `"user"` or `"assistant"` are forwarded (`"system"`, `"report"`, and unknown roles are dropped).

* **Request Body:**
  ```json
  {
    "query": "Explain the difference between pruning and quantization.",
    "model": "qwen/qwen3.8-27b",
    "history": [
      {"type": "user", "content": "Hello!"},
      {"type": "assistant", "content": "Hi! How can I help?"}
    ],
    "user_id": 1
  }
  ```
* **Response:** `text/plain` streaming chunked response.

### 1.4 Metrics Server (`start_metrics_server`)
When `METRICS_ENABLED=true`, Prometheus metrics (`/metrics` and `/health`) are served on port `9090` (default bind host `127.0.0.1`, overridden via `METRICS_HOST=0.0.0.0` inside Docker Compose).

---

## 2. Agent Communication Protocol (ACP) Schema

All inter-agent communication over RabbitMQ uses Pydantic models in `src/protocols/acp_schema.py`:

* `ACPMessage`: `sender_id`, `receiver_id` (mutually exclusive with `topic`), `topic`, `msg_type` (`ACPMsgType`), `payload`, `timestamp`.
* `ACPMsgType`: `TASK_ASSIGN`, `STATUS_UPDATE`, `DATA_SUBMIT`, `VALIDATION_REQUEST`, `VALIDATION_RESPONSE`, `LOG_BROADCAST`.
* `TaskAssignPayload`: `task_type` (`"start_research"`, `"web_search"`, `"batch_extract"`, `"synthesize_research"`, `"grounding_check"`, `"save_file"`), `task_data`, `priority`.
* `StatusUpdatePayload`: `status`, `progress`, `task_id`.
* `DataSubmitPayload`: `data_type` (`"search_results"`, `"extracted_content_batch"`, `"extracted_content"`, `"synthesis_report"`, `"grounding_check_results"`, `"file_save_result"`, plus logger telemetry `"system_alert"`, `"log_report"`, `"logger_status"`), `data`, `source`, `task_id`.
* `LogBroadcastPayload`: `level`, `message`, `component`.

---

## 3. RabbitMQ Topology (`src/message_bus/rabbitmq_bus.py`)

| Target | Exchange / Type | Queue / Binding | Notes |
|---|---|---|---|
| Direct agent messages | `sentinelarc.direct` (`direct`) | `agent.<agent_id>` (routing key `<agent_id>`) | Durable queues, manual ACKs, dead-lettered to `sentinelarc.dlx` |
| Topic broadcasts | `sentinelarc.topic.<topic>` (`topic`) | Durable subscriber queue `agent.<subscriber_id>.topic.<topic>` | Used for `logs` topic consumed by `logger_agent` |
| Dead-letter queue | `sentinelarc.dlx` (`topic`, bound with `#`) | `sentinelarc.dlq` | Receives rejected/nacked messages (`requeue=False`) |

---

## 4. SQLite Database Schema (`data/sentinelarc.db`)

Managed via SQLAlchemy models in `src/database.py` (WAL mode) and per-agent `sqlite3` caches wrapped with `contextlib.closing`:

* **Core Tables (`src/database.py`):**
  * `users`: `id`, `username`, `password_hash`, `created_at`
  * `user_sessions`: `id`, `user_id`, `token` (SHA-256 hash), `created_at`, `expires_at`
  * `login_attempts` / `registration_attempts`: lockout and IP registration rate-limit counters
  * `schema_migrations`: tracked one-time migrations (including `s4_purge_plaintext_sessions_v1` and `c1_purge_mock_document_cache_v1`)
  * `workflows`: `task_id`, `user_id`, `query`, `status`, `stage`, `error`, `stage_started_at`, `search_retries`, `fallback_dispatched`, `search_results_json`, `extracted_content_json`, `synthesis_report_json`, `grounding_results_json`, `created_at`, `updated_at`
  * `reports`: `id`, `user_id`, `file_path`, `query`, `file_size`, `checksum`, `meta_file_path`, `format`, `created_at`
* **Agent Cache Tables (TTL-enforced):**
  * `search_cache` (`query_hash`, `query`, `results_json`, `created_at`)
  * `document_cache` (`doc_hash`, `url`, `title`, `content`, `word_count`, `sections_json`, `benchmarks_json`, `method`, `created_at`)
  * `fact_check_cache` (`claim_hash`, `claim`, `premise_snippet`, `nli_verdict`, `nli_confidence`, `numerical_match`, `grounding_quote`, `epistemic_score`, `reasoning`, `cached_at`)
  * `synthesis_cache` (`query_hash`, `query`, `report_content`, `word_count`, `sources_count`, `cached_at`)
