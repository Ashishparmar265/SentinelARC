# SentinelARC Architecture Overview

This document describes the production SentinelARC architecture: a distributed multi-agent FastAPI/RabbitMQ/SQLite backend paired with a multi-tenant Streamlit frontend.

## 1. High-Level System Topology

SentinelARC separates the TLS proxy, web frontend, API gateway, message broker, and seven standalone worker processes behind Docker Compose networking (`docker-compose.optimized.yml`).

```mermaid
flowchart TD
    classDef proxy fill:#0f766e,color:#fff,stroke:#115e59,stroke-width:2px;
    classDef frontend fill:#2b303a,color:#fff,stroke:#d64933,stroke-width:2px;
    classDef backend fill:#4281a4,color:#fff,stroke:#1e3a8a,stroke-width:2px;
    classDef broker fill:#f59e0b,color:#fff,stroke:#b45309,stroke-width:2px;
    classDef python fill:#4f46e5,color:#fff,stroke:#312e81,stroke-width:2px;
    classDef storage fill:#64748b,color:#fff,stroke:#334155,stroke-width:2px;

    CADDY["Caddy Reverse Proxy (:80/:443)"]:::proxy
    UI["SentinelARC Dashboard (streamlit_app.py)"]:::frontend
    FAST["FastAPI Gateway (async_main.py :8000)"]:::backend
    DB[("SQLite DB (data/sentinelarc.db)")]:::storage
    FS["Atomic Report Files (output/reports/)"]:::storage
    RMQ[("RabbitMQ Broker (aio-pika Direct/Topic/DLQ)")]:::broker

    CADDY -->|"HTTPS"| UI
    UI -->|"X-Internal-Key HTTP/REST"| FAST
    UI -->|"Auth, Sessions, History & Stepper"| DB
    UI -->|"Read Reports & Exports"| FS
    FAST -->|"Register Workflows"| DB
    FAST <-->|"ACP TASK_ASSIGN (start_research)"| RMQ

    subgraph Workers["Standalone Worker Processes (python -m src.worker --agent ...)"]
        ORC["AsyncOrchestratorAgent"]:::python
        SA["AsyncSearchAgent"]:::python
        EX["AsyncExtractionAgent"]:::python
        SYN["AsyncSynthesisAgent"]:::python
        GC["AsyncFactCheckerAgent (Grounding Check)"]:::python
        FSAVE["AsyncFileSaveAgent"]:::python
        LOG["AsyncLoggerAgent"]:::python
    end

    RMQ <-->|"Direct Queues & Topics"| ORC
    RMQ <-->|"1. web_search"| SA
    RMQ <-->|"2. batch_extract"| EX
    RMQ <-->|"3. synthesize_research"| SYN
    RMQ <-->|"4. grounding_check"| GC
    RMQ <-->|"5. save_file"| FSAVE
    RMQ -->|"logs Topic"| LOG

    ORC <-->|"Persist Stage & Payloads"| DB
    SA & EX & SYN & GC <-->|"TTL Caches"| DB
    FSAVE -->|"Atomic Write + SHA-256"| FS
    FSAVE -->|"Insert Report Metadata"| DB
```

## 2. Component Deep Dive

### 2.1 Streamlit Frontend (`streamlit_app.py`)
- Multi-user authentication (`src/auth_utils.py`, `src/session_utils.py`) with registration, login rate-limiting/lockout, and `sentinelarc_session` cookies (`Secure`, `SameSite=Strict`).
- Reads workflow stage progress directly from the SQLite `workflows` table (`search -> extraction -> synthesis -> grounding_check -> save`) and supports cooperative cancellation via the Stop button.
- Provides streaming General AI chat through `POST /general_chat` (routed to Groq).

### 2.2 FastAPI Gateway (`async_main.py`) & Database (`src/database.py`)
- Uses FastAPI `lifespan` startup/shutdown handlers (`validate_required_env`, `initialize_system`, graceful agent/bus cleanup).
- Exposes `GET /health` (unauthenticated), `POST /research` (`X-Internal-Key` + concurrency/hourly rate limits), and `POST /general_chat` (`X-Internal-Key` + model allowlist + `user`/`assistant` role filtering).
- Publishes `start_research` ACP messages onto RabbitMQ (or dispatches to in-process agents when `RUN_IN_PROCESS_AGENTS=true`).

### 2.3 Message Bus (`src/message_bus/rabbitmq_bus.py`)
- Implemented with real `aio_pika` (`connect_robust`).
- Uses a direct exchange (`sentinelarc.direct`) mapped to durable per-agent queues (`agent.<agent_id>`), per-topic topic exchanges (`sentinelarc.topic.<topic>`), a dead-letter exchange/queue (`sentinelarc.dlx` / `sentinelarc.dlq`), manual ACKs/NACKs, QoS prefetch (`RABBITMQ_PREFETCH_COUNT`), and automatic reconnect with exponential backoff.

### 2.4 Distributed Worker Pipeline (`src/worker.py` & `src/agents/`)
Each agent runs in its own container via `python -m src.worker --agent <name>` and is coordinated by `AsyncOrchestratorAgent`:

1. **Search Agent (`AsyncSearchAgent`):**
   - Queries OpenAlex, Semantic Scholar, arXiv, PubMed, and Crossref concurrently with per-source timeout/hedging guards.
   - Uses Groq **LLM query expansion** (`_expand_query_with_llm`), computes Citation Velocity ($\text{citations}/\max(1, \Delta t)$), detects anchor outliers ($\ge 3\times$ batch median), expands 1-hop OpenAlex citation lineage, and applies a Groq **LLM relevance filter** before sorting by `(is_anchor, citation_velocity)`.
   - Caches search results in SQLite `search_cache` (`SEARCH_CACHE_TTL_HOURS=24`, rejecting empty/degraded results).

2. **Extraction Agent (`AsyncExtractionAgent`):**
   - Bounded concurrency (`asyncio.Semaphore(5)`).
   - Cascading retrieval: native `pypdf` PDF parsing (`MAX_PDF_BYTES=20 MB`, executed on a worker thread via `asyncio.to_thread`) -> **open-access full-text discovery (Unpaywall)** (skipped if `CONTACT_EMAIL` is unset) -> SSRF-guarded `httpx` + `trafilatura` HTML fetch (`src/web_fetch.py`: 10s timeout, 5 MB cap, max 3 redirects, private/loopback/link-local IP rejection per hop) -> **CORE open-access API** -> abstract fallback.
   - Performs IMRAD sectioning, reference stripping, and regex benchmark extraction; caches valid extractions in `document_cache`.

3. **Synthesis Agent (`AsyncSynthesisAgent`):**
   - Produces a 5-part structured literature survey with comparative Markdown technical tables and inline `[Title](URL)` citations using Groq (`GROQ_MODEL` -> `openai/gpt-oss-20b` -> deterministic `src/fallback.py` fallback), cached in `synthesis_cache`.

4. **Grounding Check Agent (`AsyncFactCheckerAgent`):**
   - Runs **after** synthesis (`grounding_check` stage).
   - Splits synthesized prose into claim sentences, flags uncited sentences as `unsupported`, and evaluates each cited `[Title](URL)` claim strictly against the text of the source it cites via Groq NLI (`ENTAILMENT` / `NEUTRAL` / `CONTRADICTION`) plus numerical anchoring.
   - Inserts a Report Grounding Check banner into the report (`supported` / `unsupported` / `contradicted` counts, setting confidence to `None` / `Unverified` when zero cited claims could be checked). Caches verdicts in `fact_check_cache`.

5. **File Save Agent (`AsyncFileSaveAgent`):**
   - Validates paths against `ALLOWED_ROOTS` directly (no MCP filesystem server), atomically writes Markdown + `.meta.json` sidecar + HTML export via `tempfile` + `os.fsync()` + `os.replace()`, computes real SHA-256 checksums, and registers reports in SQLite (`reports` table) only for valid positive `user_id`s.

6. **Logger Agent (`AsyncLoggerAgent`):**
   - Subscribes to the `logs` topic (`sentinelarc.topic.logs`) to aggregate workflow telemetry and audit logs.

## 3. Monitoring & Experimental Directories
- Prometheus scrapes `synapse-agents:9090/metrics` across the internal Docker bridge network when `METRICS_ENABLED=true` and `METRICS_HOST=0.0.0.0`.
- `phantom-supervisor/` (C++ AMQP/CRIU prototype) and `deploy/k8s-experimental/` (draft Kubernetes manifests) are **experimental and unmaintained**; neither is used in production containers or Compose stacks.
