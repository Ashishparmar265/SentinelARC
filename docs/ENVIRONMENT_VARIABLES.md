# Environment Variables Specification

Copy [`.env.example`](../.env.example) to `.env` at the repository root and set strong values before launching SentinelARC. Never commit `.env`.

---

## 1. Security & Core Services

| Variable | Description | Default Value | Required |
|---|---|---|---|
| `INTERNAL_API_KEY` | Shared secret sent in `X-Internal-Key` header between Streamlit and FastAPI gateway. | *None* | **Yes** |
| `ALLOWED_CHAT_MODELS` | Comma-separated Groq model IDs allowed by `POST /general_chat`. | `qwen/qwen3.8-27b,openai/gpt-oss-20b,llama-3.1-8b-instant` | No |
| `RABBITMQ_DEFAULT_USER` | RabbitMQ username (used by Compose). | *None* | **Yes** (Compose) |
| `RABBITMQ_DEFAULT_PASS` | RabbitMQ password (used by Compose). | *None* | **Yes** (Compose) |
| `RABBITMQ_URL` | AMQP connection URL (`amqp://user:pass@host:5672/`). | *None* | **Yes** |
| `RABBITMQ_PREFETCH_COUNT` | Per-channel QoS prefetch count for `aio-pika` consumers. | `10` | No |
| `GF_SECURITY_ADMIN_USER` | Grafana admin username (`docker-compose.optimized.yml`). | *None* | **Yes** (Prod Compose) |
| `GF_SECURITY_ADMIN_PASSWORD` | Grafana admin password (`docker-compose.optimized.yml`). | *None* | **Yes** (Prod Compose) |
| `SYNAPSE_API_URL` | FastAPI gateway URL used by `streamlit_app.py`. | `http://localhost:8000` (local) / `http://synapse-agents:8000` (Compose) | No |
| `DATABASE_URL` | SQLAlchemy connection URL (`sqlite:////app/data/sentinelarc.db` in Docker). | `sqlite:///data/sentinelarc.db` | No |
| `ALLOWED_ROOTS` | Comma-separated filesystem roots allowed for direct atomic report writes (`AsyncFileSaveAgent`). | `output,temp,/app/output,/app/temp` | No |
| `RUN_IN_PROCESS_AGENTS` | Run all 7 agents inside the `async_main.py` process instead of standalone `src.worker` containers. | `false` | No |

---

## 2. LLM Provider & Scholarly Research APIs

| Variable | Description | Default Value | Impact |
|---|---|---|---|
| `GROQ_API_KEY` | Groq API key used for LLM query expansion, relevance filtering, synthesis, NLI grounding checks, and General AI chat. | *None* | **Recommended** (General AI returns 503 if unset) |
| `GROQ_MODEL` | Primary Groq model for agent pipeline tasks. | `qwen/qwen3.8-27b` | Controls search/synthesis/NLI model |
| `CONTACT_EMAIL` | Optional contact email for polite scholarly API `User-Agent` and Unpaywall `email=` query param. | `""` (empty) | **Unpaywall is skipped when unset**; plain User-Agent sent |
| `CORE_API_KEY` | Optional API key for CORE open-access repository (`api.core.ac.uk`). | *None* | Higher CORE rate limits |
| `SEMANTIC_SCHOLAR_API_KEY` | Optional Semantic Scholar Graph API key. | *None* | Higher Semantic Scholar rate limits |

---

## 3. Stage Timeouts, Load Limits & Caches

| Variable | Description | Default Value |
|---|---|---|
| `STAGE_TIMEOUT_SEARCH` | Search stage watchdog timeout (seconds). | `30` |
| `STAGE_TIMEOUT_EXTRACTION` | Extraction stage watchdog timeout (seconds). | `90` |
| `STAGE_TIMEOUT_SYNTHESIS` | Synthesis stage watchdog timeout (seconds). | `120` |
| `STAGE_TIMEOUT_GROUNDING_CHECK` | Post-synthesis grounding check watchdog timeout (seconds; falls back to `STAGE_TIMEOUT_FACT_CHECK`). | `90` |
| `STAGE_TIMEOUT_SAVE` | File save stage watchdog timeout (seconds). | `30` |
| `MAX_USER_CONCURRENT_WORKFLOWS` | Max concurrent `in_progress` workflows per user. | `1` |
| `MAX_USER_WORKFLOWS_PER_HOUR` | Max workflows started per user within a rolling hour. | `10` |
| `MAX_CONCURRENT_WORKFLOWS` | Global concurrent `in_progress` workflow cap. | `3` |
| `STALE_WORKFLOW_MINUTES` | Age threshold for ignoring or failing stale `in_progress` rows. | `15` |
| `SEARCH_CACHE_TTL_HOURS` | Expiration in hours for `search_cache`. | `24` |
| `DOC_CACHE_TTL_HOURS` | Expiration in hours for `document_cache`. | `24` |
| `FACT_CACHE_TTL_HOURS` | Expiration in hours for `fact_check_cache`. | `24` |
| `SYNTHESIS_CACHE_TTL_HOURS` | Expiration in hours for `synthesis_cache`. | `24` |
| `MAX_PDF_BYTES` | Maximum streamed PDF size accepted by `AsyncExtractionAgent`. | `20971520` (20 MB) |

---

## 4. Telemetry & Logging

| Variable | Description | Default Value |
|---|---|---|
| `METRICS_ENABLED` | Enable Prometheus `/metrics` server inside `async_main.py`. | `false` (`true` in `.env.example` / Compose) |
| `METRICS_HOST` | Bind host for metrics server (`0.0.0.0` in `docker-compose.optimized.yml`). | `127.0.0.1` |
| `LOG_LEVEL` | Python logging level across gateway and worker processes. | `INFO` |
