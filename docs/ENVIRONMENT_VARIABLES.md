# Environment Variables Specification

> **Configuration Guide**: Comprehensive documentation of environment variables for SentinelARC microservices, agents, MCP servers, and Streamlit UI.

Environment variables should be supplied via a root `.env` file (not committed to git; see `.env.example`) or injected directly into container orchestration secrets/manifests (Docker, Kubernetes `synapse-secrets`).

---

## 1. Security & Core Inter-Service Communication

| Variable | Description | Default Value | Required? |
|---|---|---|---|
| `INTERNAL_API_KEY` | Shared secret sent in `X-Internal-Key` header between Streamlit and FastAPI agents API. | *None (must be set)* | **Yes** (Agents & UI) |
| `ALLOWED_CHAT_MODELS` | Comma-separated allowlist of models accepted by `/general_chat`. | `llama3.1:8b` | No |
| `RABBITMQ_DEFAULT_USER` | RabbitMQ broker username (must not use committed defaults). | *None (must be set)* | **Yes** (Compose / K8s Secret) |
| `RABBITMQ_DEFAULT_PASS` | RabbitMQ broker password (must not use committed defaults). | *None (must be set)* | **Yes** (Compose / K8s Secret) |
| `RABBITMQ_URL` | AMQP connection URI for the RabbitMQ message broker. | *None (must be set)* | **Yes** (Agents & MCP) |
| `GF_SECURITY_ADMIN_USER` | Grafana admin username. | `admin` | **Yes** (Grafana) |
| `GF_SECURITY_ADMIN_PASSWORD` | Grafana admin password. | *None (must be set)* | **Yes** (Grafana) |
| `SYNAPSE_API_URL` | URL used by the Streamlit frontend to communicate with the FastAPI backend. | `http://synapse-agents:8000` | **Yes** (Streamlit) |
| `DATABASE_URL` | SQLAlchemy database URL for persisted users, sessions, reports, and workflows. | `sqlite:////app/data/sentinelarc.db` (in Docker) | **Yes** (Agents & UI) |

---

## 2. Model Context Protocol (MCP) Configuration

| Variable | Description | Default Value | Required? |
|---|---|---|---|
| `PRIMARY_TOOLING_URL` | Endpoint for the Primary Tooling MCP Server (web search & extraction). | `http://primary-tooling-server:8001` | **Yes** (Agents) |
| `FILESYSTEM_URL` | Endpoint for the Filesystem MCP Server (sandboxed file persistence). | `http://filesystem-server:8002` | **Yes** (Agents) |
| `SERVER_TYPE` | Defines MCP server mode (`primary_tooling` or `filesystem`). | N/A | **Yes** (MCP Containers) |
| `ALLOWED_ROOTS` | Comma-separated directory whitelist enforced by the MCP Roots security model. | `/app/output,/app/temp,output,temp` | **Yes** (Filesystem MCP) |

---

## 3. LLM Inference & External Research APIs

| Variable | Description | Default / Recommended | Purpose & Impact |
|---|---|---|---|
| `GROQ_API_KEY` | Authentication key for Groq Cloud API. | *User-provided* | **Strongly Recommended**: Powers high-speed LLM inference for HyDE search expansion, reranking, NLI fact-checking, and 5-part synthesis. |
| `GROQ_MODEL` | Specific LLM checkpoint used via Groq. | `qwen/qwen3.8-27b` | Selects reasoning vs. speed balance. |
| `OLLAMA_BASE_URL` | Endpoint for local Ollama server if running offline. | `http://localhost:11434` | Automatic fallback when `GROQ_API_KEY` is absent or rate-limited. |
| `CORE_API_KEY` | API key for CORE academic repository (`api.core.ac.uk`). | *Optional* | Grants higher rate limits for open-access full-text PDF paywall bypass. |
| `SEMANTIC_SCHOLAR_API_KEY` | Semantic Scholar academic API key. | *Optional* | Raises unauthenticated rate limit threshold (prevents 429 backoffs). |

---

## 4. Pipeline Timeouts, Load Limits & Cache Configuration

| Variable | Description | Default Value |
|---|---|---|
| `STAGE_TIMEOUT_SEARCH` | Per-stage watchdog timeout for search (seconds). | `30` |
| `STAGE_TIMEOUT_EXTRACTION` | Per-stage watchdog timeout for extraction (seconds). | `90` |
| `STAGE_TIMEOUT_FACT_CHECK` | Per-stage watchdog timeout for fact-checking (seconds). | `90` |
| `STAGE_TIMEOUT_SYNTHESIS` | Per-stage watchdog timeout for synthesis (seconds). | `120` |
| `STAGE_TIMEOUT_SAVE` | Per-stage watchdog timeout for file save (seconds). | `30` |
| `MAX_USER_CONCURRENT_WORKFLOWS` | Max simultaneously running workflows per user. | `1` |
| `MAX_USER_WORKFLOWS_PER_HOUR` | Max workflows started per user per rolling hour. | `10` |
| `MAX_CONCURRENT_WORKFLOWS` | Global cap on concurrently running workflows. | `3` |
| `SEARCH_CACHE_TTL_HOURS` | TTL in hours for `search_cache`. | `24` |
| `DOC_CACHE_TTL_HOURS` | TTL in hours for `document_cache`. | `24` |
| `FACT_CACHE_TTL_HOURS` | TTL in hours for `fact_check_cache`. | `24` |
| `SYNTHESIS_CACHE_TTL_HOURS` | TTL in hours for `synthesis_cache`. | `24` |
| `MAX_PDF_BYTES` | Maximum PDF download size in bytes (20 MB). | `20971520` |

---

## 5. Application, Logging & Telemetry Settings

| Variable | Description | Default Value | Options |
|---|---|---|---|
| `PORT` | Local network binding port for service processes. | `8000` (Core), `8001` (Tooling), `8002` (FS), `8501` (UI) | Valid port number |
| `LOG_LEVEL` | Application logging verbosity across agents and MCP servers. | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `METRICS_ENABLED` | Toggles Prometheus metrics instrumentation on `/metrics`. | `true` | `true`, `false` |
| `PYTHONPATH` | Python sys.path override for module imports. | `/app` | Absolute path string |

---

## 6. Example `.env` File

See [.env.example](../.env.example) for a complete template with placeholder values. Never commit `.env` or real credentials to version control.
