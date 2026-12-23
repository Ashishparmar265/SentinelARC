# SentinelARC Hardening Changelog

> **Historical Context Note:** Parts 0–4 below record the initial `hardening/security-logic-tests` branch against the pre-cleanup codebase, where `RabbitMQBus` still contained a `MockConnection` in-memory stub and placeholder MCP servers (`primary-tooling-server`, `filesystem-server`) still existed. Part 5 (`Credibility & hygiene cleanup`) removed those fake/stub components and replaced them with real `aio-pika` RabbitMQ messaging, standalone worker processes, and SSRF-guarded extraction.

---

## Part 0 — Test Infrastructure

### T0. Dev dependencies, test fixtures, and integration test quarantine
- **What changed:** Added `requirements-dev.txt` and `pytest.ini` (`asyncio_mode = auto`, skipping `@pytest.mark.integration` by default). Created `tests/conftest.py` providing per-test isolated temporary SQLite databases via `DATABASE_URL` (`temp_db`), `FakeMessageBus` replacing the pre-cleanup `MockConnection` stub (and later the real `aio-pika` RabbitMQ bus in A1), `mock_groq` (mocking sync `Groq` and `AsyncGroq`), `mock_http` (mocking scholarly APIs and PDF URLs), and an autouse external-socket network blocker (`block_external_network`). Quarantined `tests/integration/test_e2e_workflow.py` with `@pytest.mark.integration`.
- **Files touched:** `requirements-dev.txt`, `pytest.ini`, `tests/conftest.py`, `tests/integration/test_e2e_workflow.py`, `tests/test_filesystem_and_file_save.py`, `tests/test_fixtures_smoke.py`.
- **Tests:** `tests/test_fixtures_smoke.py`, `tests/test_filesystem_and_file_save.py`.

---

## Part 1 — Security

### S1. Database moved out of git and protected across deploys
- **What changed:** Moved default SQLite database location to `/app/data/sentinelarc.db` (`data/sentinelarc.db` locally), added `data/` and `backups/` to `.gitignore`, and added `get_database_url()`, `get_sqlite_path()`, and one-time `migrate_legacy_db_if_needed()` in `src/database.py` (invoked on startup in `init_db()` and `async_main.py`). Replaced all hardcoded `db_candidates` / `output/sentinelarc.db` paths in `src/agents/*.py` with `get_sqlite_path()`. Bind-mounted `./data:/app/data` and set `DATABASE_URL=sqlite:////app/data/sentinelarc.db` in `docker-compose.optimized.yml` and `docker-compose.yml`, and created `/app/data` in `docker/agents.Dockerfile` and `docker/streamlit.Dockerfile`. Untracked `output/sentinelarc.db` and `output/reports/**` via `git rm --cached` while preserving local files. Updated `.github/workflows/deploy.yml` to back up `data/sentinelarc.db` (and legacy `output/sentinelarc.db` if present) to `backups/` keeping the last 10 snapshots before `git reset --hard` without modifying `data/`.
- **Files touched:** `.gitignore`, `src/database.py`, `src/agents/async_search_agent.py`, `src/agents/async_extraction_agent.py`, `src/agents/async_fact_checker_agent.py`, `src/agents/async_synthesis_agent.py`, `src/agents/async_file_save_agent.py`, `async_main.py`, `docker-compose.optimized.yml`, `docker-compose.yml`, `docker/agents.Dockerfile`, `docker/streamlit.Dockerfile`, `.github/workflows/deploy.yml` (plus untracked `output/` index entries).
- **Tests:** `tests/test_s1_database_path.py`, `tests/test_filesystem_and_file_save.py::test_file_save_agent_components`.

### S2. Internal ports closed and Prometheus admin API removed
- **What changed:** Removed public `ports:` bindings from `rabbitmq`, historical MCP services (`primary-tooling-server`, `filesystem-server`, later deleted in C1), `synapse-agents`, `synapse-streamlit`, `prometheus`, and `grafana` in `docker-compose.optimized.yml` so only `caddy` exposes ports 80 and 443. Removed `--web.enable-admin-api` from the `prometheus` command. *(At that stage `privileged: true` stayed on `synapse-agents` for the experimental CRIU supervisor, which was removed from production in A2.)*
- **Files touched:** `docker-compose.optimized.yml`.
- **Tests:** `tests/test_s2_compose_security.py`.

### S3. Agents API authentication and request payload validation
- **What changed:** Added `validate_required_env()` on FastAPI startup and `__main__` in `async_main.py` to refuse starting if `INTERNAL_API_KEY` is unset. Added `verify_internal_key` FastAPI dependency using `secrets.compare_digest` on `X-Internal-Key` (returning HTTP 401 when missing or incorrect) on `/research` and `/general_chat`, keeping `/health` open. Added Pydantic constraints on `ResearchRequest` (`query` non-empty after strip, `<= 1000` chars) and `GeneralChatRequest` (`query` non-empty after strip, `<= 4000` chars, `history <= 20` items), plus `ALLOWED_CHAT_MODELS` allowlist enforcement (default `llama3.1:8b`, HTTP 400 otherwise). Updated `streamlit_app.py` `trigger_research` and `trigger_general_ai` to send `X-Internal-Key` and populate the model selector from `ALLOWED_CHAT_MODELS`. Passed `INTERNAL_API_KEY` and `ALLOWED_CHAT_MODELS` in compose files.
- **Files touched:** `async_main.py`, `streamlit_app.py`, `docker-compose.optimized.yml`, `docker-compose.yml`.
- **Tests:** `tests/test_s3_api_auth_and_validation.py`.

### S4. Secure cookie sessions with expiration and hashed storage
- **What changed:** Removed all session usage of `st.query_params["session"]` from `streamlit_app.py`. Implemented `st.context.cookies` reading paired with a minimal JS cookie setter/clearer via `streamlit.components.v1.html` setting `Secure; SameSite=Strict` (`sentinelarc_session`), and pinned `streamlit==1.58.0` in `docker/requirements-streamlit.txt`. Added `expires_at` (with automatic `PRAGMA table_info` migration) and `SchemaMigration` (`schema_migrations` table) to `src/database.py`, including one-time migration `s4_purge_plaintext_sessions_v1` that wipes all legacy rows in `user_sessions`. Updated `src/session_utils.py` to store `SHA-256(token)` instead of raw tokens, enforce 7-day TTL for "Keep me signed in" and 12-hour TTL otherwise, delete expired sessions on `verify_session`, and delete sessions on logout while clearing the browser cookie.
- **Files touched:** `src/database.py`, `src/session_utils.py`, `streamlit_app.py`, `docker/requirements-streamlit.txt`.
- **Tests:** `tests/test_s4_sessions.py`.

### S5. Login lockout, registration validation & IP rate limiting, and mandatory passlib
- **What changed:** Added `LoginAttempt` (`login_attempts`) and `RegistrationAttempt` (`registration_attempts`) tables to `src/database.py`, and changed `User.hash_password` to raise `RuntimeError` if `passlib` is unavailable instead of returning a `mock_...` string. Created `src/auth_utils.py` implementing 15-minute username lockout after 5 failed attempts within 15 minutes, identical error messages (`"Invalid username or password."`) for unknown usernames and wrong passwords, registration validation (username `^[A-Za-z0-9_.-]{3,30}$`, password `>= 8` chars), and IP-based registration rate limiting (max 3/hour using `X-Forwarded-For`, failing open when header is absent). Wired into `streamlit_app.py` login and registration forms.
- **Files touched:** `src/database.py`, `src/auth_utils.py`, `streamlit_app.py`.
- **Tests:** `tests/test_s5_auth_policy.py`.

### S6. Default credentials removed and `.env.example` added
- **What changed:** Replaced hardcoded `synapse123` credentials across `docker-compose.optimized.yml`, `docker-compose.yml`, `async_main.py`, `k8s/`, and `docs/ENVIRONMENT_VARIABLES.md` with environment variables / Kubernetes `Secret` references (`k8s/secret.example.yaml`). Required `RABBITMQ_URL` explicitly in `async_main.initialize_system()`. Added `.env.example` with placeholder values and updated `docs/ENVIRONMENT_VARIABLES.md`.
- **Files touched:** `docker-compose.optimized.yml`, `docker-compose.yml`, `async_main.py`, `k8s/configmap.yaml`, `k8s/secret.example.yaml`, `k8s/rabbitmq-deployment.yaml`, `k8s/agents-deployment.yaml`, `k8s/primary-server-deployment.yaml`, `k8s/filesystem-server-deployment.yaml`, `.env.example`, `docs/ENVIRONMENT_VARIABLES.md`.
- **Tests:** `tests/test_s6_no_default_credentials.py`.

### S7. Caddy security headers
- **What changed:** Added `Strict-Transport-Security`, `X-Content-Type-Options "nosniff"`, `Referrer-Policy "no-referrer"`, and `X-Frame-Options "DENY"` headers in `Caddyfile` while preserving `reverse_proxy synapse-streamlit:8501` WebSocket proxying.
- **Files touched:** `Caddyfile`.
- **Tests:** `tests/test_s7_caddy.py`.

---

## Part 2 — Logic Bugs

### L1. Never assign orphaned reports to user 1
- **What changed:** Updated `AsyncFileSaveAgent._persist_db_record` with `_parse_valid_user_id` so invalid, non-positive, boolean, or missing `user_id` values log an error, skip SQLite insertion, return `False`, and cause `_save_file_securely` to emit a failure `STATUS_UPDATE` instead of registering the report under user 1.
- **Files touched:** `src/agents/async_file_save_agent.py`.
- **Tests:** `tests/test_l1_orphaned_reports.py`.

### L2. Ignore unknown or missing `task_id`s instead of auto-creating workflows
- **What changed:** Replaced `_get_or_create_workflow` in `AsyncOrchestratorAgent` result, failure, and completion handlers with `_get_workflow`, which ignores unknown/missing `task_id`s with a warning instead of creating `user_id=0` empty-query workflows. Updated `get_workflow_status` to return `status: "unknown"` without mutating `active_workflows`.
- **Files touched:** `src/agents/async_orchestrator.py`.
- **Tests:** `tests/test_l2_unknown_task_id.py`.

### L3. Persisted `workflows` table, stage watchdog timeouts, and fallback reports on any failure
- **What changed:** Added `Workflow` (`workflows`) model to `src/database.py` (`task_id`, `user_id`, `query`, `status`, `stage`, `error`, `created_at`, `updated_at`) and shared `build_fallback_report()` in `src/fallback.py` (reused by both `AsyncSynthesisAgent` and `AsyncOrchestratorAgent`). Updated `AsyncOrchestratorAgent` to persist every stage transition, run `check_stage_timeouts()` from `periodic_task()` with env-configurable per-stage timeouts (`STAGE_TIMEOUT_SEARCH=30`, `STAGE_TIMEOUT_EXTRACTION=90`, `STAGE_TIMEOUT_FACT_CHECK=90`, `STAGE_TIMEOUT_SYNTHESIS=120`, `STAGE_TIMEOUT_SAVE=30`), handle failures/timeouts at any stage with `failed`/`timed_out` status + reason + fallback report persistence without overwriting terminal error statuses when fallback saves finish, and propagate `task_id` on worker error statuses across all worker agents.
- **Files touched:** `src/database.py`, `src/fallback.py`, `src/agents/async_orchestrator.py`, `src/agents/async_synthesis_agent.py`, `src/agents/async_search_agent.py`, `src/agents/async_extraction_agent.py`, `src/agents/async_fact_checker_agent.py`, `src/agents/async_file_save_agent.py`.
- **Tests:** `tests/test_l3_workflows_watchdog.py`.

### L4. Drive Streamlit stepper from persisted `workflows` table
- **What changed:** Replaced time-based stage estimation and `.flag` file polling in `streamlit_app.py` with `get_workflow_progress`, `get_active_in_progress_workflow`, and `compute_stepper_state` backed by the `workflows` table. Polling stops immediately on any terminal status (`completed`, `failed`, `timed_out`, `cancelled`), and failures/timeouts display their persisted `error` reason.
- **Files touched:** `streamlit_app.py`.
- **Tests:** `tests/test_l4_ui_stepper.py`.

### L5. Stop button cancels workflow in backend
- **What changed:** Added `cancel_workflow(user_id, task_id)` in `streamlit_app.py` (wired to the Stop Search button) to mark the user's workflow `cancelled` in SQLite. Updated `AsyncOrchestratorAgent` with `_is_task_cancelled(task_id)` checked in `_handle_status_update`, `_handle_data_submission`, and `check_stage_timeouts` so further messages for cancelled tasks are dropped cleanly.
- **Files touched:** `streamlit_app.py`, `src/agents/async_orchestrator.py`.
- **Tests:** `tests/test_l5_cancel_workflow.py`.

### L6. No default confidence when nothing was verified
- **What changed:** Removed fake synthetic premise/hypothesis fallback pairs and the `0.85` default in `AsyncFactCheckerAgent` (`overall_confidence=None`, `consensus_status="UNVERIFIED"` when no claims/evidence are evaluated). Updated `AsyncOrchestratorAgent._handle_fact_check_results` to avoid defaulting to `0.85` or crashing on `None`. Updated `AsyncSynthesisAgent._build_consensus_banner` to avoid defaulting to `0.88` and render an explicit `UNVERIFIED` / `Unverified` banner when confidence is `None` or fact-check data is empty.
- **Files touched:** `src/agents/async_fact_checker_agent.py`, `src/agents/async_orchestrator.py`, `src/agents/async_synthesis_agent.py`.
- **Tests:** `tests/test_l6_no_default_confidence.py`.

### L7. Contested consensus penalty only lowers scores
- **What changed:** Changed `max(0.60, avg_confidence - 0.08)` to `max(0.0, avg_confidence - 0.08)` in `src/agents/async_fact_checker_agent.py` so contested consensus never inflates low confidence scores.
- **Files touched:** `src/agents/async_fact_checker_agent.py`.
- **Tests:** `tests/test_l7_confidence_penalty.py`.

### L8. Enforce cache TTLs and reject empty, degraded, and fallback cache entries
- **What changed:** Added shared `utc_timestamp_str()`, `get_cache_ttl_hours()`, and `is_cache_fresh()` helpers in `src/database.py`. Updated `search_cache` (`SEARCH_CACHE_TTL_HOURS=24`, rejecting empty or degraded/error-tainted results), `document_cache` (`DOC_CACHE_TTL_HOURS=24`, schema auto-upgrade, rejecting fallback/unsuccessful extractions), `fact_check_cache` (`FACT_CACHE_TTL_HOURS=24`, skipping heuristic fallback entries), and `synthesis_cache` (`SYNTHESIS_CACHE_TTL_HOURS=24`, rejecting empty, fallback, or error reports).
- **Files touched:** `src/database.py`, `src/agents/async_search_agent.py`, `src/agents/async_extraction_agent.py`, `src/agents/async_fact_checker_agent.py`, `src/agents/async_synthesis_agent.py`.
- **Tests:** `tests/test_l8_cache_ttls.py`.

### L9. Merge and dedupe search results on low-confidence retry
- **What changed:** Added `_normalize_doi`, `_normalize_title`, and `_merge_and_dedupe_papers` in `AsyncOrchestratorAgent` and updated `_handle_search_results` to merge and deduplicate across retry rounds by normalized DOI (with normalized-title fallback) instead of overwriting round 1 results.
- **Files touched:** `src/agents/async_orchestrator.py`.
- **Tests:** `tests/test_l9_search_retry_merge.py`.

### L10. Disambiguate report filenames to prevent same-second overwrites
- **What changed:** Appended sanitized `task_id` and a short UUID suffix (`uuid.uuid4().hex[:6]`) to generated filenames in `AsyncFileSaveAgent._save_file_securely`.
- **Files touched:** `src/agents/async_file_save_agent.py`.
- **Tests:** `tests/test_l10_report_filenames.py`.

### L11. Read query from `.meta.json` sidecar during disk backfill
- **What changed:** Extracted `_backfill_reports_from_disk(user_id, reports_dir)` at module level in `streamlit_app.py`, reading `query` from the companion `.meta.json` sidecar and falling back to `"(unknown query)"` instead of `last_query`.
- **Files touched:** `streamlit_app.py`.
- **Tests:** `tests/test_l11_backfill_sidecar.py`.

### L12. Async Groq calls, threaded PyPDF2 parsing, and 20 MB PDF download cap
- **What changed:** Converted Groq calls in `AsyncSearchAgent` (HyDE & rerank) and `AsyncFactCheckerAgent` (NLI) from sync `Groq` to `AsyncGroq`. Split `AsyncExtractionAgent._fetch_pdf_text_async` into streamed download (`_download_pdf_bytes_sync` checking `Content-Length` and aborting streams above `MAX_PDF_BYTES` = 20 MB) and threaded PyPDF2 extraction (`_extract_pdf_text_sync`), both executed via `asyncio.to_thread`.
- **Files touched:** `src/agents/async_search_agent.py`, `src/agents/async_fact_checker_agent.py`, `src/agents/async_extraction_agent.py`.
- **Tests:** `tests/test_l12_async_and_pdf_cap.py`.

### L13. HTML escaping and safe Markdown rendering in HTML export
- **What changed:** Escaped `query`, `timestamp_str`, and `task_id` via `html.escape(..., quote=True)` in `AsyncFileSaveAgent._generate_html_report`, switched to `MarkdownIt("commonmark", {"html": False})` (with HTML escaping in the fallback renderer too), and declared `markdown-it-py>=3.0.0` in `docker/requirements-agents.txt` and `requirements.txt`.
- **Files touched:** `src/agents/async_file_save_agent.py`, `docker/requirements-agents.txt`, `requirements.txt`.
- **Tests:** `tests/test_l13_html_escaping.py`.

### L14. Prune failed, cancelled, and timed-out workflows older than 1 hour
- **What changed:** Updated `AsyncOrchestratorAgent._prune_old_workflows` (and invoked it from `periodic_task`) to remove `failed`, `cancelled`, and `timed_out` workflows older than 1 hour, and prune excess terminal workflows above `max_workflows`.
- **Files touched:** `src/agents/async_orchestrator.py`.
- **Tests:** `tests/test_l14_prune_workflows.py`.

### L15. Per-user and global workflow concurrency & hourly rate limits
- **What changed:** Added synchronous `register_workflow()` on `AsyncOrchestratorAgent` and `check_workflow_limits()` on `/research` in `async_main.py` enforcing per-user concurrent limit (`MAX_USER_CONCURRENT_WORKFLOWS`, default `1`), per-user hourly limit (`MAX_USER_WORKFLOWS_PER_HOUR`, default `10`), and global concurrent workflow cap (`MAX_CONCURRENT_WORKFLOWS`, default `3`), returning HTTP 429 with a clear rejection reason surfaced by `streamlit_app.trigger_research`.
- **Files touched:** `src/database.py`, `src/agents/async_orchestrator.py`, `async_main.py`, `streamlit_app.py`.
- **Tests:** `tests/test_l15_load_limits.py`.

---

## Part 3 — Additional Tests, Hardening & CI

- **Orchestrator State Machine (`tests/test_p3_orchestrator_state_machine.py`):** End-to-end happy path across all 6 agents via `FakeMessageBus`, plus failure and timeout injection at every stage (`search`, `extraction`, `fact_check`, `synthesis`, `save`) verifying terminal DB status and fallback report generation.
- **Multi-Tenant Isolation (`streamlit_app.py`, `tests/test_p3_multi_tenant_isolation.py`):** Fixed `delete_report` so it never unlinks files when the DB ownership check fails and restricts deletions/reads (`read_report(..., user_id=...)`) to the owning user's directory; verified user A cannot list, read, or delete user B's reports.
- **Filesystem Security (`src/mcp_servers/fastapi_filesystem_server.py`, `tests/test_p3_filesystem_security.py`):** Updated `list_directory` to exclude symlinks and verified `../`, absolute paths, and symlink escapes are rejected on every `/tools/*` endpoint.
- **Auth Coverage (`tests/test_s3_api_auth_and_validation.py`, `tests/test_s4_sessions.py`, `tests/test_s5_auth_policy.py`):** Covers lockout, expired sessions, registration rate limiting, missing/incorrect `X-Internal-Key` → 401, and `ALLOWED_CHAT_MODELS`.
- **Report Quality Validator (`src/quality.py`, `tests/test_p3_quality_validator.py`):** Implemented pure `validate_report_quality()` verifying sections, citation URL syntax, source DOI grounding, source count / fallback marking, and confidence banner consistency.
- **CI Pipeline (`.github/workflows/deploy.yml`):** Added `requirements-dev.txt` installation and `pytest -q --cov=src --cov=async_main` to `lint-and-test`, gating `deploy-to-oracle-cloud` (`needs: lint-and-test`).

---

## Part 4 — Blockers Found in Independent Review

### B1. Copy legacy DB to `data/` before `git reset --hard` (commit `203f9d9`)
- **What changed:** `.github/workflows/deploy.yml` now copies `output/sentinelarc.db` to `data/sentinelarc.db` when the latter does not exist, *before* `git fetch` / `git reset --hard`. Without this, the reset deletes the newly-untracked `output/sentinelarc.db` and the app's startup migration finds nothing, so it starts with an empty database.
- **Files touched:** `.github/workflows/deploy.yml`.
- **Tests:** `tests/test_b1_deploy_migration.py`.

### B2. Recover orphaned `in_progress` workflows after restart (commit `96b43f3`)
- **What changed:** `AsyncOrchestratorAgent.start()` calls `recover_interrupted_workflows()`, which marks persisted `in_progress` rows as `failed` ("Interrupted by server restart"). `check_workflow_limits()` in `async_main.py` ignores `in_progress` workflows not updated within `STALE_WORKFLOW_MINUTES` (default 15). Previously a restart could block a user's research permanently, and after 3 such rows the global limit blocked every user.
- **Files touched:** `src/agents/async_orchestrator.py`, `async_main.py`.
- **Tests:** `tests/test_b2_orphaned_workflows.py`.

### B3. Ignore late results for workflows no longer in progress (commit `578c3d8`)
- **What changed:** `_get_workflow(..., require_in_progress=True)` is used by stage completion handlers so results for `timed_out`, `failed` or `cancelled` workflows no longer move the pipeline forward and produce a duplicate report.
- **Files touched:** `src/agents/async_orchestrator.py`.
- **Tests:** `tests/test_b3_late_results.py`.

---

## Part 5 — Credibility & hygiene cleanup

Branch: `cleanup/credibility-and-hygiene`

### C1. Remove mock MCP servers and replace with SSRF-guarded extraction + direct atomic save
- **What changed:** Replaced `browse_and_extract` with SSRF-guarded `httpx` + `trafilatura` extraction (`src/web_fetch.py`), switched `AsyncFileSaveAgent` to direct `ALLOWED_ROOTS` atomic writes, added DB migration `c1_purge_mock_document_cache_v1` removing placeholder cache rows, and deleted `src/mcp_servers/*`, `mcp_schemas.py`, and MCP Docker/K8s definitions.
- **Tests:** `tests/test_c1_extraction_ssrf.py`, `tests/test_p3_filesystem_security.py`, `tests/test_filesystem_and_file_save.py`.

### C2. Honest SHA-256 verification badge
- **What changed:** Added `format_checksum_badge()` in `streamlit_app.py` so no SHA-256 badge renders when `checksum` is `None`.
- **Tests:** `tests/test_c2_checksum_badge.py`.

### C3. Post-synthesis Report Grounding Check
- **What changed:** Moved `fact_checker_agent` after `synthesis` (`search -> extraction -> synthesis -> grounding_check -> save`), checked cited sentences against cited source text via NLI (`ENTAILMENT` / `NEUTRAL` / `CONTRADICTION`), counted uncited sentences as `unsupported`, removed circular self-extraction and unfounded consensus/retry claims, and set confidence to `None` when nothing could be checked.
- **Tests:** `tests/test_c3_grounding_check.py`, `tests/test_p3_orchestrator_state_machine.py`, `tests/test_l4_ui_stepper.py`, `tests/test_l6_no_default_confidence.py`.

### C4. Honest feature naming
- **What changed:** Renamed HyDE -> LLM query expansion (`_expand_query_with_llm`, unused keywords removed), Cross-encoder reranking -> LLM relevance filter (documented sort by `(is_anchor, citation_velocity)`), Paywall bypass -> open-access full-text discovery (Unpaywall / CORE).
- **Tests:** `tests/test_c4_honest_naming.py`.

### C5. Configurable `CONTACT_EMAIL` and repository User-Agent
- **What changed:** Replaced hardcoded deepmind email across `src/` with `get_contact_email()` and `get_scholarly_user_agent()`, skipping Unpaywall cleanly when `CONTACT_EMAIL` is unset.
- **Tests:** `tests/test_c5_contact_email.py`.

### A1. Real `aio-pika` RabbitMQ bus, standalone workers, persisted orchestrator state, and CI integration
- **What changed:** Rewrote `src/message_bus/rabbitmq_bus.py` with `aio-pika` topic/direct/DLQ exchanges, manual ACKs, QoS prefetch, and backoff reconnect; added `src/worker.py`; persisted orchestrator workflow state in SQLite; added worker services to Compose and `integration-rabbitmq` to CI.
- **Tests:** `tests/test_a1_rabbitmq_and_workers.py`, `tests/integration/test_rabbitmq_bus_integration.py`.

### A2–A5. Runtime cleanup & honesty
- **A2:** Removed CRIU/Phantom Supervisor from production image/compose; fixed `std::atomic` / `system()` checks and documented limitations in `phantom-supervisor/`.
- **A3:** Removed Node 22, Playwright, Chromium, `pika`, `mcp`, `langchain-mcp-adapters`, and `langchain-openai` (`tests/test_a3_image_bloat.py`).
- **A4:** Removed Ollama binary/package and routed `/general_chat` via Groq `ALLOWED_CHAT_MODELS` with explicit UI/API error handling (`tests/test_a4_general_chat_groq.py`).
- **A5:** Moved unmaintained draft Kubernetes manifests to `deploy/k8s-experimental/` with an explicit `README.md`.

### X1–X4. Security leftovers
- **X1:** Deleted dead SSE/MCP client code (removing both `eval` calls) from `src/agents/async_base_agent.py` (`tests/test_x1_no_eval_or_dead_mcp.py`).
- **X2:** Restricted `/general_chat` history strictly to `user` and `assistant` roles (`tests/test_x2_chat_history_roles.py`).
- **X3:** Wrapped all `sqlite3.connect` calls in `src/` with `contextlib.closing` (`tests/test_x3_sqlite_closing.py`, verified under `-W error::ResourceWarning`).
- **X4:** Documented non-`HttpOnly` session cookies and per-username lockout under `Known limitations` in `docs/SECURITY_AUDIT_AND_HARDENING.md`.

### H1–H5. Repo hygiene
- Removed dead scratch scripts/files (`H1`), moved personal notes to gitignored `private-notes/` (`H2`), replaced `.gitignore` with clean Python rules (`H3`), standardized runtime branding while keeping Yan Cotta attribution + `Origins & Credits` (`H4`), and updated `TODO.md` (`H5`).

### P1–P4 & D1–D2. Packaging, CI, framework updates, and docs
- **P1–P2:** Unified root `requirements.txt` around `docker/requirements-*.txt`, copied `src/` into `docker/streamlit.Dockerfile`, split dev bind mounts into `docker-compose.dev.yml` (`tests/test_p2_docker_no_source_mounts.py`).
- **P3:** Configured `ruff` (`E,F,W,I,B,UP`) in `pyproject.toml`, replaced `xml.etree.ElementTree` with `defusedxml`, added `ruff check .`, `bandit -r src -ll`, and `--cov-fail-under=75` to CI.
- **P4:** Migrated `@app.on_event("startup")` to FastAPI `lifespan` and `PyPDF2` to `pypdf` (`tests/test_p4_lifespan_and_pypdf.py`).
- **D1–D2:** Rewrote `README.md` and synchronized all surviving `docs/` files, deleting `MCP_IN_DEPTH.md` and `line_by_line_explanation.md`.
- **Files touched:** `src/agents/async_orchestrator.py`.
- **Tests:** `tests/test_b3_late_results.py`.

## Part 6 — Second Review and Live-Stack Verification (R1–R2)

Verified by building `docker-compose.optimized.yml`, booting RabbitMQ, the API, Streamlit, Prometheus and all seven workers, and running real research queries (real Groq, real scholarly APIs).

- **R1:** Replaced the retired Groq model `llama-3.1-8b-instant` in `ALLOWED_CHAT_MODELS` defaults with `openai/gpt-oss-120b`; workers now serve `/metrics` and Prometheus scrapes each one.
- **R2 — found by review:**
  - SQLite now really runs in WAL mode with a 10 s busy timeout (`build_engine()` / `configure_sqlite_connection()` in `src/database.py`); the docs claimed WAL before this.
  - PDF downloads (`_open_public_pdf_stream`) apply the SSRF guard to the URL and every redirect hop.
  - Cited sentences beyond the 12-check NLI budget, or whose source text is missing, are "unchecked" instead of "unsupported", and block a `GROUNDED` status.
  - `POST /research` deletes the workflow row when the RabbitMQ publish fails and returns 503, so the user is not locked out for 15 minutes.
  - The API retries initialization with backoff, `/health` returns 503 with `init_error` until ready, `synapse-agents` has a Docker healthcheck, and Streamlit waits for it.
  - The Grafana dashboard queries only metrics that exist (agent task throughput, RabbitMQ ready/unacked, scrape targets up); the `node-exporter` scrape job was removed.
  - `scripts/health_check.py` checks containers, `/health` and per-agent queue consumers via `docker exec` (no hard-coded `guest:guest`; ports are not published).
  - Replaced the broken Docker-SDK e2e test with `tests/integration/test_pipeline_over_rabbitmq.py`; CI runs all of `tests/integration/`.
  - Removed the unused `docker/optimized.Dockerfile`; the eight agent services share one `sentinelarc-agents:latest` image.
- **R2 — found only by running the stack:**
  - **Boot race:** nine processes ran `init_db()` at once and crashed with `table schema_migrations already exists` / `database is locked` (four workers restarted). `init_db()` now holds a cross-process `flock` beside the DB file (`tests/test_r2_review_fixes.py::test_concurrent_init_db_across_processes_does_not_race`).
  - **Dead task counter:** `synapse_agent_tasks_processed_total` was incremented only in the abstract `handle_message`, which every agent overrides, so it never moved. It is now counted in the bus subscription wrapper.
  - **Grounding saw a table of contents:** NLI received the first ~1,800 characters of each full-text PDF (title page and contents), so almost every verdict was neutral. It now gets the passages most relevant to each claim.
  - **Uncheckable citations:** when synthesis falls back to `openai/gpt-oss-20b` it may write "Source 3" instead of `[Title](URL)`; `link_source_references()` rewrites those into links. Uncited sentences are labelled "uncited" in the banner.
- **Tests:** `tests/test_r1_models_and_worker_metrics.py`, `tests/test_r2_review_fixes.py`, `tests/integration/test_pipeline_over_rabbitmq.py`.

---

## Part 7 — Third Review (R3)

- **A1:** Extracted `sync_chat_history()`, `start_new_chat()`, and `select_report_in_chat()` in `streamlit_app.py`, gating initial load on `history_initialized` and seeding `shown_reports` with all existing report paths so "New Research Query" and historical selection are preserved across reruns.
- **A2:** Added `NOT GROUNDED` status (when `checked_claims > 0`, `supported_claims == 0`, `contradicted_claims == 0`) and `support_rate` (`supported_claims / checked_claims`) in `src/agents/async_fact_checker_agent.py`, updated `build_grounding_banner()` to display Support Rate and label `overall_confidence` as mean NLI confidence, updated `docs/USER_GUIDE.md`, and removed the item from `TODO.md`.
- **A3:** Changed NLI `fact_check_cache` key hashing in `src/agents/async_fact_checker_agent.py` from `premise[:350]` to the full `premise` so longer context windows do not collide.
- **A4:** Ran deduplicated Crossref DOI verification concurrently with `asyncio.gather(..., return_exceptions=True)` in `src/agents/async_fact_checker_agent.py` (exceptions map cleanly to `False`).
- **A5:** Wired `CORE_API_KEY` (`Authorization: Bearer <key>`) into `AsyncExtractionAgent._fetch_core_open_access_text()` at request time when configured (omitted when unset, never logged).
- **A6:** Reused `GROQ_MODEL` -> `"openai/gpt-oss-20b"` fallback across Groq query expansion and relevance filtering in `AsyncSearchAgent`, caching a single lazy `AsyncGroq` client per agent instance.
- **A7:** Removed unreachable `broaden_perspectives` branch in `src/agents/async_search_agent.py` and unreachable `data_type == "search_results"` handler in `AsyncSynthesisAgent.handle_message()`.
- **A8:** Fixed `RUN_IN_PROCESS_AGENTS` in `docs/CONTRIBUTING.md`, fixed `DataSubmitPayload` (`"grounding_check_results"`, etc.) and `sentinelarc.dlx` (`topic`, `#`) in `docs/API_REFERENCE.md`, made `scripts/{integration_test,performance_test,monitor_system}.py` read `SYNAPSE_API_URL` and `RABBITMQ_MGMT_URL` (targeting `docker-compose.yml`), and recorded deferred items in `TODO.md`.
- **Part B (non-root containers):** Switched `docker/agents.Dockerfile` and `docker/streamlit.Dockerfile` to unprivileged `app` (`USER 10001:10001`) with readable `/app`, updated `AsyncFileSaveAgent._write_atomic_direct()` (and emergency orchestrator fallback writes) to set `0o640` files / `0o750` dirs instead of `NamedTemporaryFile`'s `0o600`, and documented the one-time `sudo chown -R 10001:10001 data output` upgrade step under `Before deploying this version` in `docs/PRODUCTION_DEPLOYMENT.md`.
- **Reviewed, not changed:** `rabbitmq_prometheus` is enabled by default in the official `rabbitmq:3-management` image (scrape target verified up); shared SQLite file / single orchestrator, no DLQ consumer (`sentinelarc.dlq`), sync DB calls on event loops, no `mypy`, and Streamlit polling are deliberate or deferred trade-offs (last four tracked in `TODO.md`).
- **Tests:** `tests/test_r3_review_fixes.py`.
