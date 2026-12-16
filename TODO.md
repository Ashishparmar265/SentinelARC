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
- [ ] **Expanded Distributed Worker & Live E2E Tests:** Run `tests/integration/test_e2e_workflow.py` against a live multi-container RabbitMQ compose stack in CI.
- [ ] **Experimental Prototype Work:** CRIU checkpoint/restore ideas live solely in [`phantom-supervisor/README.md`](phantom-supervisor/README.md) as unscheduled experimental future work.
