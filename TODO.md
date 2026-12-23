# SentinelARC - Future Work & Technical Debt

## Completed Milestones
- [x] **Concurrent Multi-Tenant Orchestrator & Persisted State**
  - Replaced flat orchestrator instance attributes with task-scoped dictionaries (`active_workflows[task_id]`) backed by the SQLite `workflows` table, stage watchdog timeouts, stale-workflow recovery, and cooperative cancellation.
- [x] **Multi-Source Scholarly Retrieval, Open-Access Extraction & Post-Synthesis Grounding**
  - Concurrent search across OpenAlex, Semantic Scholar, arXiv, PubMed, and Crossref with Groq LLM query expansion, citation-velocity anchor detection, and LLM relevance filtering (`async_search_agent.py`).
  - Open-access full-text discovery via Unpaywall and CORE, SSRF-guarded `httpx` + `trafilatura` HTML extraction, PDF stream parsing, and IMRAD segmentation (`async_extraction_agent.py`).
  - Post-synthesis Report Grounding Check verifying cited sentences against cited source text via NLI (`async_fact_checker_agent.py`), paired with 5-part structured synthesis (`async_synthesis_agent.py`) and atomic file persistence with SHA-256 checksums (`async_file_save_agent.py`).
- [x] **Distributed Workers via RabbitMQ (`aio-pika`)**
  - Real `aio-pika` topic/direct exchange messaging (`src/message_bus/rabbitmq_bus.py`), dead-letter queue handling, and standalone per-agent worker processes (`python -m src.worker --agent <name>`).

## General Backlog
- [ ] **Production Monitoring & Alerting:** Configure Grafana alert rules for stuck workflows, Groq error rates, and RabbitMQ dead-letter queue depth; wire `src/quality.py` into scheduled report quality audits.
- [ ] **Proxy-Side `HttpOnly` Auth Cookies:** Terminate session cookies at Caddy or an auth proxy rather than setting client-side cookies in Streamlit.
- [ ] **Container-Level E2E in CI:** Boot `docker-compose.optimized.yml` in CI and drive one research request through the real containers (the in-process pipeline already runs over a real broker in `tests/integration/test_pipeline_over_rabbitmq.py`).
- [ ] **Dead-Letter Queue Consumer:** Add an alerting or replay consumer for `sentinelarc.dlq` messages instead of leaving rejected deliveries unconsumed.
- [ ] **Async Database Access:** Move synchronous SQLAlchemy and `sqlite3` calls off agent/API event loops (via `asyncio.to_thread` or `aiosqlite`).
- [ ] **Static Type Checking (`mypy`):** Enforce type annotations with `mypy` in local tooling and CI alongside `ruff` and `bandit`.
- [ ] **Push-Based UI Progress Updates:** Replace the `streamlit_app.py` polling rerun loop with `st.fragment` or server-pushed updates.
- [ ] **Experimental Prototype Work:** CRIU checkpoint/restore ideas live solely in [`phantom-supervisor/README.md`](phantom-supervisor/README.md) as unscheduled experimental future work.
