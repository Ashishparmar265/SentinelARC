# Contributing to SentinelARC

> **Developer Guidelines**: Local environment setup, running the distributed stack, coding conventions, and test verification.

---

## 1. Local Development Setup

### Prerequisites
- Python 3.11+
- Docker and Docker Compose (for running RabbitMQ, Monitoring, or containerized workers)

### Step-by-Step Environment Setup

1. **Clone the repository:**
   ```bash
   git clone https://github.com/Ashishparmar265/SentinelARC.git
   cd SentinelARC
   ```

2. **Create and activate a Python virtual environment:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

3. **Install dependencies:**
   `docker/requirements-*.txt` is the source of truth; root `requirements.txt` includes both runtime files, and `requirements-dev.txt` installs test and lint tooling:
   ```bash
   # Install combined runtime dependencies (agents + Streamlit UI):
   pip install -r requirements.txt

   # Or install per-service subsets directly:
   pip install -r docker/requirements-agents.txt
   pip install -r docker/requirements-streamlit.txt

   # Install test, lint, and security tooling:
   pip install -r requirements-dev.txt
   ```

4. **Configure environment variables:**
   Copy `.env.example` to `.env` and populate at least `INTERNAL_API_KEY`, `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS`, `RABBITMQ_URL`, and `GROQ_API_KEY` (optionally set `CONTACT_EMAIL` for Unpaywall/polite scholarly pools):
   ```bash
   cp .env.example .env
   ```

---

## 2. Running SentinelARC During Development

### Method A: Development Docker Compose (Bind-Mounted Source)
`docker-compose.dev.yml` layers source bind mounts (`./src`, `./async_main.py`, `./streamlit_app.py`) on top of the production stack for live code edits:
```bash
docker compose -f docker-compose.optimized.yml -f docker-compose.dev.yml up -d --build
```

For production-like immutable container builds (without source bind mounts):
```bash
docker compose -f docker-compose.optimized.yml up -d --build
```

### Method B: Local Multi-Process Execution (IDE / Debugger)
1. **Start RabbitMQ** (via Docker):
   ```bash
   docker compose -f docker-compose.optimized.yml up -d rabbitmq
   ```
2. **Start the FastAPI API gateway** (`RABBITMQ_URL` pointed at `localhost:5672`):
   ```bash
   python async_main.py
   ```
3. **Start the standalone agent workers** (or set `ENABLE_IN_PROCESS_AGENTS=true` for single-process local runs):
   ```bash
   for agent in orchestrator search_agent extraction_agent fact_checker_agent synthesis_agent file_save_agent logger_agent; do
     python -m src.worker --agent "$agent" &
   done
   ```
4. **Start the Streamlit UI (in a separate terminal):**
   ```bash
   streamlit run streamlit_app.py
   ```

---

## 3. Testing & Verification

Unit tests run completely offline (outbound sockets are blocked and LLMs/HTTP APIs are mocked in `tests/conftest.py`):

```bash
# Run full unit/regression test suite:
pytest -q

# Run strict ResourceWarning check:
pytest -q -W error::ResourceWarning

# Run coverage report matching CI:
pytest -q --cov=src --cov=async_main --cov-report=term-missing

# Lint and security static analysis:
ruff check .
bandit -r src -ll
```

---

## 4. Coding Standards & Architectural Conventions

1. **Strict Asynchrony**: I/O inside agent handlers and web fetches must use `async`/`await` (e.g., `httpx`, `aio_pika`, `AsyncGroq`) or run blocking parsers (`pypdf`, `trafilatura`) via `asyncio.to_thread`.
2. **Task-Scoped State & Persistence**: Active workflows must never live solely in flat class attributes; persist state via SQLite (`Workflow` in `src/database.py`) keyed by `task_id` so workers remain isolated and restartable.
3. **Strict Resource Hygiene**: Wrap all raw `sqlite3.connect(...)` calls in `contextlib.closing(...)`, and apply SSRF checks (`src/web_fetch.validate_public_url`) to any external URL fetches.
4. **POSIX Atomic Writes**: Artifact writes (`src/agents/async_file_save_agent.py`) write to a temp file in the target directory, `fsync()`, compute a real SHA-256 checksum, and atomically swap via `os.replace()`.
5. **Logging**: Use Python's `logging` module (`logger.info`, `logger.warning`, `logger.error`) rather than bare `print()` calls in production agent code.
