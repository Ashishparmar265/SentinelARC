# SentinelARC Architecture & Flow Documentation

> **System Architecture**: SentinelARC coordinates seven specialized Python agents over RabbitMQ (`aio-pika`), persisting workflow state, user sessions, and multi-tier TTL caches in SQLite while serving research workflows and Groq-backed chat from a Streamlit dashboard and FastAPI gateway.

---

## 1. Distributed Hub-and-Spoke Pipeline

```text
                          ┌──────────────────────────┐
                          │   Streamlit Web UI       │
                          │   (streamlit_app.py)     │
                          └─────────────┬────────────┘
                                        │ HTTP POST /research (X-Internal-Key)
                                        ▼
                          ┌──────────────────────────┐
                          │   FastAPI Gateway        │
                          │   (async_main.py :8000)  │
                          └─────────────┬────────────┘
                                        │ AMQP TASK_ASSIGN (start_research)
                                        ▼
                          ┌──────────────────────────┐
                          │ AsyncOrchestratorAgent   │
                          │ (SQLite-Backed Hub)      │
                          └─────────────┬────────────┘
                                        │
        ┌───────────────────────────────┴───────────────────────────────┐
        ▼                               ▼                               ▼
┌──────────────────────┐    ┌──────────────────────┐    ┌──────────────────────┐
│  AsyncSearchAgent    │    │ AsyncExtractionAgent │    │ AsyncSynthesisAgent  │
│ - LLM Query Expand   │    │ - Native pypdf       │    │ - 5-Part Survey      │
│ - 5 Scholarly APIs   │    │ - Unpaywall / CORE   │    │ - Tech Matrix Table  │
│ - Citation Velocity  │    │ - SSRF web_fetch     │    │ - Inline [Title](URL)│
│ - LLM Relevance Filt │    │ - IMRAD + Benchmarks │    │ - Fallback Builder   │
└──────────┬───────────┘    └──────────┬───────────┘    └──────────┬───────────┘
           └───────────────────────────┼───────────────────────────────┘
                                       ▼
                     ┌───────────────────────────────────┐
                     │ AsyncFactCheckerAgent             │
                     │ (Post-Synthesis Grounding Check)  │
                     │ - Sentence Claim Extraction       │
                     │ - Cited-Source NLI Verification   │
                     │ - Banner & Verdict Summary        │
                     └─────────────────┬─────────────────┘
                                       │
                                       ▼
                     ┌───────────────────────────────────┐
                     │ AsyncFileSaveAgent                │
                     │ - ALLOWED_ROOTS Check             │
                     │ - Atomic Tempfile + os.replace    │
                     │ - SHA-256 + .meta.json + .html    │
                     │ - SQLite reports Row Insert       │
                     └─────────────────┬─────────────────┘
                                       │
                                       ▼
                     ┌───────────────────────────────────┐
                     │ Workflow Complete (SQLite State)  │
                     │ (Streamlit polls workflows table) │
                     └───────────────────────────────────┘
```

### Key Control-Plane Properties
1. **Persisted State Machine:** `AsyncOrchestratorAgent` stores workflow metadata and stage payloads both in `active_workflows[task_id]` and in the SQLite `workflows` table (`stage`, `stage_started_at`, `search_retries`, `fallback_dispatched`, `*_json` payloads) so worker restarts can mark stale jobs failed or reload recent active workflows cleanly.
2. **Stage Watchdogs & Cooperative Cancellation:** `periodic_task()` enforces configurable timeouts per stage (`STAGE_TIMEOUT_SEARCH`, `STAGE_TIMEOUT_EXTRACTION`, `STAGE_TIMEOUT_SYNTHESIS`, `STAGE_TIMEOUT_GROUNDING_CHECK`, `STAGE_TIMEOUT_SAVE`). Non-`in_progress` workflows (cancelled, failed, timed out) ignore late arriving results (`B3`).

---

## 2. Research Lifecycle Stages

### Stage 0: Auth, Limits & Request Dispatch (`streamlit_app.py` -> `async_main.py`)
1. Users authenticate via `passlib`/`bcrypt` (`SHA-256` + `base64` pre-hash) with per-username login lockouts and timed/hashed `sentinelarc_session` cookies (`Secure; SameSite=Strict`).
2. `POST /research` checks `X-Internal-Key`, validates `ResearchRequest`, enforces per-user concurrent/hourly and global concurrent limits (`check_workflow_limits`), inserts a `Workflow` row in SQLite, and publishes `start_research` via RabbitMQ (`RabbitMQBus`) to `orchestrator`.
3. Streamlit polls `workflows` (`stage` in `["search", "extraction", "synthesis", "grounding_check", "save"]`) until a terminal status (`completed`, `failed`, `timed_out`, `cancelled`) appears.

### Stage 1: `search` (`src/agents/async_search_agent.py`)
1. **LLM Query Expansion:** Optionally expands the user query via Groq (`AsyncGroq`) when `GROQ_API_KEY` is configured (`_expand_query_with_llm`).
2. **Multi-Source Search:** Concurrently queries OpenAlex, Semantic Scholar, arXiv (Atom XML parsed via `defusedxml`), PubMed, and Crossref.
3. **Scoring & Filtering:** Computes citation velocity, flags anchor papers (`>= 3x` batch median), expands 1-hop OpenAlex citation lineage for top anchors, runs an **LLM relevance filter** over candidates via Groq, and sorts results by `(is_anchor, citation_velocity)`.
4. **Caching:** Reads/writes non-degraded search results to `search_cache` (`SEARCH_CACHE_TTL_HOURS=24`).

### Stage 2: `extraction` (`src/agents/async_extraction_agent.py`)
1. **Bounded Concurrency:** Processes up to 8 candidate papers under `asyncio.Semaphore(5)`.
2. **Retrieval Cascade:**
   - **Native PDF stream:** Downloads PDFs up to `MAX_PDF_BYTES` (default 20 MB) and parses via `pypdf` on a worker thread (`asyncio.to_thread`).
   - **Open-access discovery (Unpaywall):** Looks up OA PDF/HTML locations via Unpaywall when DOI and `CONTACT_EMAIL` are configured (skipped otherwise).
   - **Safe HTML web fetch (`src/web_fetch.py`):** Uses `httpx` GET (`http`/`https` only, 10s timeout, 5 MB streamed cap, max 3 redirects) with DNS/IP SSRF validation on every hop and `trafilatura.extract` readable-text extraction.
   - **CORE open-access fallback:** Queries CORE API when `CORE_API_KEY` is configured or open endpoints allow.
   - **Abstract fallback:** Uses paper abstract metadata if full text cannot be retrieved.
3. **IMRAD & Benchmarks:** Segments document sections, strips trailing bibliography past the midpoint, extracts numerical benchmark snippets, and caches successful non-fallback extractions in `document_cache` (`DOC_CACHE_TTL_HOURS=24`).

### Stage 3: `synthesis` (`src/agents/async_synthesis_agent.py`)
1. Generates a Comparative Technical Matrix table (`📄 Full Text` vs `📝 Abstract` retrieval status, datasets/metrics where extracted) and calls Groq (`GROQ_MODEL` -> secondary `openai/gpt-oss-20b` -> deterministic `build_fallback_report()` fallback) to produce a structured 5-part survey with inline clickable citations `[Paper Title](URL)`.
2. Caches valid non-fallback surveys in `synthesis_cache` (`SYNTHESIS_CACHE_TTL_HOURS=24`).

### Stage 4: `grounding_check` (`src/agents/async_fact_checker_agent.py`)
1. **Sentence & Citation Splitting:** Splits the synthesized report prose into claim sentences (`extract_report_claims`), identifying sentences containing inline markdown citations `[Title](URL)` vs uncited claims (counted as `unsupported`).
2. **Cited-Source NLI Evaluation:** Matches each cited claim URL/title strictly to its retrieved source text (via normalized URL/DOI/title lookup) and runs Groq NLI (`ENTAILMENT`, `NEUTRAL`, `CONTRADICTION`) plus numerical token checks.
3. **Report Banner Insertion:** Computes honest counts (`supported`, `unsupported`, `contradicted`, `neutral`) and confidence (`None` / `Unverified` when `checked == 0`), inserting the Report Grounding Check banner directly into the report (`inject_grounding_banner`). Caches individual NLI checks in `fact_check_cache`.

### Stage 5: `save` (`src/agents/async_file_save_agent.py`)
1. Validates destination paths directly against `ALLOWED_ROOTS` (blocking traversal and symlinks).
2. Atomically writes `.md`, `.meta.json` (with real SHA-256 digest and grounding summary), and escaped `.html` (`MarkdownIt("commonmark", {"html": False})`) via temp files + `os.fsync()` + `os.replace()`.
3. Inserts the report row into SQLite `reports` only when `user_id` validates as a positive integer (`L1`), then notifies the orchestrator to complete the workflow.

---

## 3. Dual Execution Modes

| Feature | Research AI (`POST /research`) | General AI Chat (`POST /general_chat`) |
|---|---|---|
| **Backend Path** | FastAPI -> RabbitMQ -> 7 workers | FastAPI -> Groq `AsyncGroq` stream |
| **Model Allowlist** | `GROQ_MODEL` (agents) | `ALLOWED_CHAT_MODELS` |
| **Role Validation** | Structured `ResearchRequest` | Strict `user` / `assistant` history roles (`X2`) |
| **Outputs** | `.md`, `.meta.json`, `.html`, SQLite row | Plain-text streaming chunks |
