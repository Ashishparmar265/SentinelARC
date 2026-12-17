# SentinelARC

SentinelARC is an asynchronous, distributed multi-agent framework for automated academic literature discovery, open-access full-text extraction, structured synthesis, and post-synthesis grounding verification. It coordinates specialized Python worker processes over RabbitMQ (`aio-pika`), persists workflow and report state in SQLite, uses Groq LLMs for query expansion, filtering, synthesis, and NLI checks, and serves results through a multi-tenant Streamlit web dashboard behind a FastAPI gateway.

## Key Features

* **Multi-Source Scholarly Retrieval:** Concurrently queries OpenAlex, Semantic Scholar, arXiv, PubMed, and Crossref (DOI metadata resolution), enhanced with Groq **LLM query expansion** and TTL-backed SQLite search caching.
* **Citation Velocity & LLM Relevance Filtering:** Detects high-velocity anchor papers (`>= 3x` batch citation-velocity median), expands 1-hop citation lineage via OpenAlex, and applies a Groq **LLM relevance filter** before sorting results by `(is_anchor, citation_velocity)`.
* **Open-Access Full-Text Discovery & SSRF-Guarded Extraction:** Runs a multi-tier retrieval cascade across native `pypdf` parsing (20 MB streamed download cap), **open-access full-text discovery (Unpaywall / CORE)**, SSRF-guarded `httpx` + `trafilatura` HTML extraction (10s timeout, 5 MB cap, max 3 redirects, private/loopback/link-local IP blocking per hop), and abstract fallback, followed by IMRAD sectioning and numerical benchmark regex extraction.
* **5-Part Literature Survey & Comparative Matrix:** Synthesizes sources via Groq into a structured 5-part survey with automated Markdown comparison tables and inline clickable citations (`[Paper Title](URL)`), with deterministic fallback report generation when LLM endpoints fail.
* **Post-Synthesis Report Grounding Check:** Evaluates the synthesized report sentence-by-sentence (`search -> extraction -> synthesis -> grounding_check -> save`), counts uncited assertions as `unsupported`, evaluates cited `[Title](URL)` claims strictly against their cited source via Groq NLI (`ENTAILMENT`, `NEUTRAL`, `CONTRADICTION`), and inserts a transparent summary banner (`Unverified` with `confidence=None` when nothing could be checked).
* **Real Distributed RabbitMQ Bus & Worker Processes:** Uses `aio-pika` topic and direct exchanges (`sentinelarc.topic.*`, `sentinelarc.direct`), durable per-agent queues, manual ACKs, QoS prefetch, reconnect backoff, and dead-letter queues (`sentinelarc.dlx` / `sentinelarc.dlq`), running seven standalone worker processes (`python -m src.worker --agent <name>`) with SQLite-backed orchestrator state.
* **Multi-Tenant Streamlit UI & General AI Chat:** Provides user registration and login (`passlib`/`bcrypt`), per-username lockout, session cookies, live stage stepper, atomic report writes with SHA-256 verification badges, Markdown/HTML/PDF export, and streaming General AI chat routed via Groq.

## Architecture

```mermaid
flowchart TD
    classDef proxy fill:#0f766e,color:#fff,stroke:#115e59,stroke-width:2px;
    classDef ui fill:#2b303a,color:#fff,stroke:#d64933,stroke-width:2px;
    classDef api fill:#4281a4,color:#fff,stroke:#1e3a8a,stroke-width:2px;
    classDef broker fill:#f59e0b,color:#fff,stroke:#b45309,stroke-width:2px;
    classDef worker fill:#4f46e5,color:#fff,stroke:#312e81,stroke-width:2px;
    classDef storage fill:#64748b,color:#fff,stroke:#334155,stroke-width:2px;

    CADDY["Caddy Reverse Proxy (80/443)"]:::proxy
    UI["Streamlit Dashboard (streamlit_app.py)"]:::ui
    API["FastAPI Gateway (async_main.py :8000)"]:::api
    RMQ[("RabbitMQ Broker (aio-pika Direct/Topic/DLQ)")]:::broker
    DB[("SQLite State & Caches (data/sentinelarc.db)")]:::storage
    FS["Atomic Report Files (output/reports/)"]:::storage

    CADDY -->|"HTTPS"| UI
    UI -->|"X-Internal-Key HTTP/REST"| API
    UI -->|"Auth, Sessions, History & Stepper"| DB
    UI -->|"Read Export Artifacts"| FS
    API -->|"Workflow Dispatch & Registration"| DB
    API <-->|"ACP Messages (start_research)"| RMQ

    subgraph Workers["Standalone Worker Processes (python -m src.worker --agent ...)"]
        ORC["Orchestrator"]:::worker
        SA["Search Agent"]:::worker
        EX["Extraction Agent"]:::worker
        SYN["Synthesis Agent"]:::worker
        GC["Grounding Check Agent"]:::worker
        FSA["File Save Agent"]:::worker
        LOG["Logger Agent"]:::worker
    end

    RMQ <-->|"Stage 1: search"| SA
    RMQ <-->|"Stage 2: extraction"| EX
    RMQ <-->|"Stage 3: synthesis"| SYN
    RMQ <-->|"Stage 4: grounding_check"| GC
    RMQ <-->|"Stage 5: save"| FSA
    RMQ <-->|"Workflow Coordination"| ORC
    RMQ -->|"logs Topic"| LOG

    ORC <-->|"Persist Stage & Payloads"| DB
    SA & EX & SYN & GC <-->|"TTL Caches"| DB
    FSA -->|"Atomic Write + SHA-256"| FS
    FSA -->|"Register Report Row"| DB
```

## Getting Started

### Prerequisites
* Docker and Docker Compose (recommended for the full RabbitMQ + multi-worker stack)
* Python 3.11+ (for local development and running the test suite)

### Quickstart (Docker Compose)

1. **Clone the repository and configure environment variables:**
   ```bash
   git clone https://github.com/Ashishparmar265/SentinelARC.git
   cd SentinelARC
   cp .env.example .env
   ```
   Edit `.env` and set required secrets (`INTERNAL_API_KEY`, `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS`, `RABBITMQ_URL`, `GROQ_API_KEY`, `GF_SECURITY_ADMIN_USER`, `GF_SECURITY_ADMIN_PASSWORD`). Optionally set `CONTACT_EMAIL` to enable Unpaywall open-access lookups and polite-pool User-Agent identification.

2. **Start the local development stack (exposes `http://localhost:8501` and `:8000` directly):**
   ```bash
   docker compose up -d --build
   ```
   Or start the hardened production stack (TLS reverse proxy via Caddy on `80/443`, internal services closed to the host, Prometheus/Grafana monitoring):
   ```bash
   docker compose -f docker-compose.optimized.yml up -d --build
   ```
   For live source edits during development without rebuilding images:
   ```bash
   docker compose -f docker-compose.optimized.yml -f docker-compose.dev.yml up -d --build
   ```

### Local Python Setup & Tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

Unit tests run completely offline (sockets disabled and HTTP/LLM responses mocked in `tests/conftest.py`). RabbitMQ integration tests require a running RabbitMQ broker and are marked `@pytest.mark.integration`.

## Project Structure

```text
SentinelARC/
├── async_main.py                # FastAPI gateway (/health, /research, /general_chat)
├── streamlit_app.py             # Multi-tenant Streamlit UI & report viewer
├── docker-compose.yml           # Local multi-container stack (RabbitMQ, 7 workers, API, UI)
├── docker-compose.optimized.yml # Production stack behind Caddy with Prometheus & Grafana
├── docker-compose.dev.yml       # Optional compose override mounting local source files
├── pyproject.toml               # Ruff linter configuration
├── docker/                      # Service Dockerfiles and source-of-truth requirements-*.txt
├── src/
│   ├── agents/                  # Orchestrator, Search, Extraction, Synthesis, Grounding, FileSave, Logger
│   ├── message_bus/             # aio-pika RabbitMQ bus (topic, direct, DLQ, reconnect backoff)
│   ├── protocols/               # Pydantic ACP message schemas
│   ├── auth_utils.py            # Account registration, lockout, and credential verification
│   ├── database.py              # SQLAlchemy models, migrations, and WAL/TTL helpers
│   ├── fallback.py              # Deterministic fallback report generator
│   ├── quality.py               # Report structure & grounding summary validator
│   ├── session_utils.py         # Timed/hashed session token helpers
│   ├── web_fetch.py             # SSRF-guarded httpx + trafilatura HTML extractor
│   └── worker.py                # Standalone agent worker CLI (`python -m src.worker`)
├── deploy/k8s-experimental/     # Unmaintained experimental Kubernetes draft manifests
├── phantom-supervisor/          # Experimental C++ CRIU/AMQP prototype (not wired into production)
├── docs/                        # Architecture, security audit, API, ACP, and contributor docs
└── tests/                       # Offline unit/regression tests and opt-in integration suites
```

## Known Limitations

* **Non-`HttpOnly` Session Cookie:** Streamlit cannot emit `HttpOnly` cookies from Python, so `sentinelarc_session` uses a client-side cookie (`Secure`, `SameSite=Strict`, TTL-scoped); an XSS bug would be able to read it.
* **Per-Username Login Lockout:** Failed login lockouts track usernames rather than client IP subsets cleanly across anonymous callers, enabling targeted lockout of a known username.
* **Single-Node SQLite State:** Workflow checkpoints and TTL caches share a SQLite file (`WAL` mode), making single-VM multi-worker deployments simple but unsuitable for multi-host horizontal scaling without moving to Postgres/MySQL.
* **API Key Dependencies:** General AI chat and LLM query expansion/filtering/synthesis/NLI require `GROQ_API_KEY`; Unpaywall OA discovery requires `CONTACT_EMAIL` to be configured (skipped cleanly if unset).
* **Grounding Coverage:** The grounding check runs NLI on at most 12 cited sentences per report (the rest are reported as "cited but unchecked"), and sentences without an inline citation are reported as "uncited" rather than checked.
* **Groq Free-Tier Limits:** On Groq's on-demand tier, `qwen/qwen3.8-27b` may reject long synthesis requests (output-tokens-per-minute cap); synthesis then falls back to `openai/gpt-oss-20b`.
* **CI Coverage of the Full Stack:** CI runs the whole pipeline over a real RabbitMQ broker with Groq and the scholarly APIs mocked (`tests/integration/`); the multi-container Docker stack itself is exercised manually with `scripts/health_check.py`, not in CI.

## Documentation

* [System Architecture](docs/ARCHITECTURE.md) & [Pipeline Lifecycle Flow](docs/architecture_flow.md)
* [API & Database Reference](docs/API_REFERENCE.md) & [ACP Protocol Specification](docs/ACP_SPEC.md)
* [Environment Variables](docs/ENVIRONMENT_VARIABLES.md) & [Production Deployment](docs/PRODUCTION_DEPLOYMENT.md)
* [User Guide](docs/USER_GUIDE.md) & [Contributing Guide](docs/CONTRIBUTING.md)
* [Security Audit & Hardening Report](docs/SECURITY_AUDIT_AND_HARDENING.md) & [Hardening Changelog](docs/HARDENING_CHANGELOG.md)
* [Experimental Phantom Supervisor Prototype](phantom-supervisor/README.md) & [Experimental K8s Manifests](deploy/k8s-experimental/README.md)

## Origins & Credits

SentinelARC started from [Project Synapse](https://github.com/YanCotta/project-synapse) by **Yan Cotta** (MIT License), which established the original multi-agent FastAPI/RabbitMQ scaffold (`AsyncBaseAgent`, `ACPMessage`, and the initial agent topology).

From that baseline, **Ashish Parmar** built SentinelARC with substantial additions and production hardening:

- **Multi-source scholarly retrieval & ranking:** Concurrent adapters across OpenAlex, Semantic Scholar, arXiv, PubMed, and Crossref with Groq LLM query expansion, per-source hedging/timeouts, citation-velocity anchor detection, 1-hop citation graph expansion, and LLM relevance filtering.
- **Open-access extraction pipeline:** Unpaywall and CORE OA discovery combined with SSRF-guarded `httpx` + `trafilatura` HTML extraction, PDF stream parsing, IMRAD segmentation, and benchmark extraction.
- **Post-synthesis report grounding check & literature taxonomy:** 5-Part Literature Survey synthesis via Groq with automated technical comparison tables, inline clickable citations, and post-synthesis claim-vs-cited-source NLI grounding checks.
- **Distributed workers & persistence:** Real `aio-pika` RabbitMQ topic/direct messaging with standalone per-agent workers (`python -m src.worker`), SQLite-backed search/document/grounding/synthesis TTL caches, and SQLite workflow/report state.
- **Multi-tenant web app & reverse proxy:** Multi-user Streamlit dashboard with registration/login, passlib/bcrypt password hashing, account lockout, session tokens, live workflow stage tracking, General AI chat over Groq, atomic report writes with SHA-256 checksums, and Caddy HTTPS reverse proxy configuration.
- **Orchestrator resilience & verification:** Stage watchdog timeouts, deterministic fallback report generation, workflow cancellation/pruning/startup recovery, API key auth + request validation, security/logic/integration test suites (`tests/`), and CI deployment workflow.

## License

This project is licensed under the MIT License - see [LICENSE](LICENSE) for details.
