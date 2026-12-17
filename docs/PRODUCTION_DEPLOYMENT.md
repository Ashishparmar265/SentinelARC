# SentinelARC Production Deployment Guide

This guide covers deploying SentinelARC with Docker Compose (`docker-compose.optimized.yml`), persisting SQLite data safely, and monitoring the stack.

---

## 1. Prerequisites

- **Docker Engine** & **Docker Compose** (v2)
- Strong unique secrets populated in `.env` (never commit `.env` or runtime databases)

---

## 2. Production Service Topology (`docker-compose.optimized.yml`)

Only `caddy` publishes host ports (`80`, `443`). All internal containers communicate exclusively over `synapse-network`:

| Service | Container Name | Purpose |
|---|---|---|
| `caddy` | `synapse-caddy` | Automatic HTTPS reverse proxy (`80`, `443`) to `synapse-streamlit:8501` |
| `synapse-streamlit` | `synapse-streamlit` | Multi-user Streamlit dashboard (baked `src/` & `streamlit_app.py`) |
| `synapse-agents` | `synapse-agents` | FastAPI gateway (`:8000`) dispatching `/research` to RabbitMQ & `/general_chat` to Groq; exposes internal `/metrics` on `:9090` |
| `worker-orchestrator` | `sentinelarc-worker-orchestrator` | Runs `python -m src.worker --agent orchestrator` |
| `worker-search` | `sentinelarc-worker-search` | Runs `python -m src.worker --agent search_agent` |
| `worker-extraction` | `sentinelarc-worker-extraction` | Runs `python -m src.worker --agent extraction_agent` |
| `worker-grounding` | `sentinelarc-worker-grounding` | Runs `python -m src.worker --agent fact_checker_agent` |
| `worker-synthesis` | `sentinelarc-worker-synthesis` | Runs `python -m src.worker --agent synthesis_agent` |
| `worker-file-save` | `sentinelarc-worker-file-save` | Runs `python -m src.worker --agent file_save_agent` |
| `worker-logger` | `sentinelarc-worker-logger` | Runs `python -m src.worker --agent logger_agent` |
| `rabbitmq` | `synapse-rabbitmq` | RabbitMQ 3 management broker (`aio-pika` topic/direct/DLQ exchanges) |
| `prometheus` | `synapse-prometheus` | Scrapes internal `:9090/metrics` (`--web.enable-admin-api` disabled) |
| `grafana` | `synapse-grafana` | Monitoring dashboards (`GF_SECURITY_ADMIN_USER` / `GF_SECURITY_ADMIN_PASSWORD`) |

*(Note: Production Compose does **not** bind-mount host Python source files; rebuild images with `--build` when code changes. For local live-reload bind mounts, add `-f docker-compose.dev.yml`.)*

---

## Before deploying this version

The agent, worker, and Streamlit containers (`docker/agents.Dockerfile` and `docker/streamlit.Dockerfile`) now run as unprivileged user `app` (`10001:10001`) instead of `root`, and report files/directories are created with mode `0640`/`0750`. Existing servers that previously ran as `root` have root-owned bind mounts; run this one-time ownership migration in the repository root on the host **before** pulling and recreating the non-root containers (plus `temp` / `logs` if present):

```bash
sudo chown -R 10001:10001 data output
```

---

## 3. Deploying with Docker Compose

### Step 1: Configure `.env`
```bash
git clone https://github.com/Ashishparmar265/SentinelARC.git
cd SentinelARC
cp .env.example .env
```
Populate at minimum:
- `INTERNAL_API_KEY` (`openssl rand -hex 32`)
- `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS`, `RABBITMQ_URL`
- `GROQ_API_KEY` and `ALLOWED_CHAT_MODELS`
- `GF_SECURITY_ADMIN_USER` and `GF_SECURITY_ADMIN_PASSWORD`
- Optionally set `CONTACT_EMAIL` to enable Unpaywall OA lookups and polite scholarly API User-Agents.

### Step 2: Build & Launch
```bash
docker compose -f docker-compose.optimized.yml up -d --build
```
Check status and gateway health:
```bash
docker compose -f docker-compose.optimized.yml ps
docker compose -f docker-compose.optimized.yml exec synapse-agents curl -fsS http://localhost:8000/health
```

---

## 4. Persistence & Backups

- **SQLite Database (`/app/data/sentinelarc.db` -> `./data/sentinelarc.db`)**: Shared bind mount across API gateway, Streamlit UI, and worker containers in WAL mode.
- **Generated Reports (`/app/output/reports/` -> `./output/reports/`)**: Shared across `worker-file-save`, `worker-orchestrator`, `synapse-agents`, and `synapse-streamlit`.

Online hot backup:
```bash
mkdir -p backups
sqlite3 data/sentinelarc.db ".backup backups/sentinelarc_$(date -u +%Y%m%d_%H%M%S).db"
tar -czf backups/reports_$(date -u +%Y%m%d_%H%M%S).tar.gz output/reports/
```

---

## 5. CI/CD Pipeline & Unmaintained Drafts

- `.github/workflows/deploy.yml` runs `ruff check .`, `bandit -r src -ll`, `pytest -q --cov=src --cov=async_main --cov-fail-under=75`, and RabbitMQ integration tests (`tests/integration/test_rabbitmq_bus_integration.py`) before deploying to OCI via SSH.
- Draft Kubernetes YAML manifests live under [`deploy/k8s-experimental/`](../deploy/k8s-experimental/README.md) and are **unmaintained / not production-ready**.
- [`phantom-supervisor/`](../phantom-supervisor/README.md) is an **experimental prototype** and is not compiled into production containers.
