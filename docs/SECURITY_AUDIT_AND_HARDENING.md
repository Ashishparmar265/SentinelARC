# Security Audit & Production Hardening Report

**Date:** December 2026
**Scope:** Full codebase review of SentinelARC before its public launch, followed by the fixes and a test suite
**Result:** 7 security issues, 15 logic and reliability bugs, and 3 deployment blockers were fixed and covered by tests. The suite has 117 automated tests, and CI now blocks a deploy when any of them fail.

For the change made for each item, the files it touched and the test that covers it, see [HARDENING_CHANGELOG.md](HARDENING_CHANGELOG.md).

---

## 1. Why this was done

SentinelARC was working and deployed at `sentinel-arc.duckdns.org`, but nobody had looked for security holes, logic breaks or unusual failure behaviour, and the only automated check was a flake8 syntax lint in CI. Because a public launch post was about to send real traffic to the site, it was audited first.

## 2. How it was done

| Phase | What happened |
|---|---|
| 1. Audit | Read the whole stack: FastAPI gateway, all 7 agents, Streamlit UI, SQLite layer, Docker Compose, Caddy and CI/CD. Inspected the committed SQLite file and checked which ports on the live host accepted connections from the internet (TCP connect only). |
| 2. Plan | Grouped the findings into security fixes (before launch), logic fixes, a test suite with CI, and production monitoring. |
| 3. Implementation | One detailed prompt was handed to an AI coding agent (Antigravity), which worked on the branch `hardening/security-logic-tests` with one commit per item. For each bug it wrote a failing test first and then the fix. |
| 4. Independent review | Read the diff, rebuilt the CI environment (Python 3.11, flake8 and pytest) and wrote separate tests to try to break the new logic. This found **3 blockers** (B1–B3). |
| 5. Blocker fixes | B1–B3 were fixed test-first, and the separate review tests were re-run and now pass. |
| 6. Merge | Merged into local `main` with `--no-ff`. Not pushed yet; see the runbook in section 7. |

## 3. Audit findings

### 3.1 Security (all fixed)

| ID | Finding | Evidence | Impact |
|---|---|---|---|
| S1 | The production SQLite database was committed to git, and every deploy overwrote it | `output/sentinelarc.db` was tracked despite `.gitignore` and held 7 bcrypt password hashes and 7 session tokens that never expired. `deploy.yml` ran `git reset --hard` over the bind-mounted `./output`. | Anyone who could read the repo could log in as those users with `?session=<token>`. Each deploy rolled production data back to the committed snapshot. |
| S2 | Internal service ports were published | The live check showed **8000** (agents API) and **8501** (Streamlit over plain HTTP) open to the internet. Compose also published historical MCP ports (8001, 8002, later removed in C1), 5672, 15672, 9090 and 3000, which only the cloud firewall was blocking. | Caddy's HTTPS could be bypassed, so passwords could travel in plain text, and internal management/metrics ports were overly exposed. |
| S3 | The agents API had no authentication | `/research` took `user_id` from the request body, and `/general_chat` accepted any model name without an allowlist (historically Ollama; switched to Groq in A4). | Anyone could start research as any user, inject reports into their history, or exhaust LLM quota / CPU. |
| S4 | Session token in the URL, with no expiry | `st.query_params["session"]` | Tokens leaked through browser history, the `Referer` header and screenshots. |
| S5 | No limits on login or registration attempts and no password policy | Login and register forms | Passwords could be brute-forced and accounts created in bulk. The fallback when passlib was missing stored a `mock_` hash. |
| S6 | Default credentials committed | `synapse123` for RabbitMQ and Grafana in compose files, k8s manifests and code | Anyone with a reachable port could log in with known credentials. |
| S7 | No security headers | Caddyfile | No HSTS and no clickjacking protection. |

### 3.2 Logic and reliability (all fixed)

| ID | Bug | Symptom |
|---|---|---|
| L1 | `_persist_db_record` fell back to `uid = 1` | Reports from orphaned workflows were saved to user 1's account. |
| L2 | `_get_or_create_workflow` created workflows for unknown task IDs | Phantom workflows with `user_id=0` and an empty query (for example after a restart). |
| L3 | Only synthesis failures were handled | A failure in search, extraction, fact-checking or saving left the UI spinning for 30 minutes. |
| L4 | The progress stepper was driven by a timer | The progress shown in the UI didn't reflect what the agents were doing. |
| L5 | The Stop button only changed the UI | The backend kept running the research. |
| L6 | Confidence defaulted to `0.85` when nothing was verified | Reports showed "verified" with zero evidence. |
| L7 | `max(0.60, avg - 0.08)` for disputed findings | A low score such as 0.30 was **raised** to 0.60. |
| L8 | Caches had no expiry and stored empty results | A query that hit one bad moment returned "no papers" forever. |
| L9 | The search retry overwrote round-one results | Good papers from the first search were thrown away. |
| L10 | Report file names only had second precision | Two reports from one user in the same second overwrote each other. |
| L11 | Backfill labelled unknown reports with the current query | Reports were listed under the wrong query. |
| L12 | Synchronous Groq calls and PDF parsing ran inside the shared event loop, and PDF downloads had no size limit | One slow call froze the worker event loop, and a huge PDF could exhaust memory. *(PDF parsing later migrated from `PyPDF2` to `pypdf` in P4.)* |
| L13 | The HTML export didn't escape the query or the content | Markup in the query or paper text ran when the exported file was opened. |
| L14 | Only completed workflows were ever removed from memory | Memory grew without limit as failed workflows piled up. |
| L15 | No per-user or global load limits | A traffic spike could exhaust the Groq quota and the CPU. |

### 3.3 Blockers found when reviewing the agent's work (fixed)

| ID | Bug | Why it mattered | Fix |
|---|---|---|---|
| B1 | Untracking the database means `git reset --hard` on the server **deletes** `output/sentinelarc.db` before the app's startup migration can copy it | The first deploy would have come up with an empty database: no users and no reports. | `deploy.yml` copies `output/sentinelarc.db` to `data/sentinelarc.db` before the reset if `data/` has no copy yet. |
| B2 | Workflow rows left `in_progress` by a restart were never cleaned up, because the watchdog only looks at workflows in memory | Every deploy can leave such rows behind. The affected user is then blocked from research for good, and after 3 such rows the global limit refuses **everyone**. | The orchestrator marks leftover `in_progress` rows as `failed` ("Interrupted by server restart") when it starts, and `check_workflow_limits` ignores rows not updated for longer than `STALE_WORKFLOW_MINUTES` (default 15). |
| B3 | Results arriving after a stage had timed out still moved the workflow on to the next stage | The user got a fallback report *and* a second, real report. | Every handler that moves a workflow forward now ignores workflows whose status isn't `in_progress`. |

B2 and B3 were first shown by separate review tests that failed against the agent's code and pass after the fix. B1 follows from how `git reset --hard` treats a file that is no longer tracked: it deletes it. The same thing happened on the local machine during the merge, and the database was restored from git history into `data/`.

## 4. What changed in the system

### Architecture and runtime
- **Database location:** `data/sentinelarc.db` (`/app/data` in containers), which git doesn't track. Every agent finds it through `get_sqlite_path()` in `src/database.py`. Each deploy backs it up to `backups/`, keeping the last 10 copies.
- **Network exposure:** only Caddy publishes ports (80 and 443). Every other service is reachable only on the Docker network.
- **Service-to-service auth:** Streamlit sends an `X-Internal-Key` header, which the API checks with `secrets.compare_digest`.
- **Sessions:** a `sentinelarc_session` cookie (`Secure; SameSite=Strict`). Only the token's SHA-256 hash is stored, and sessions expire after 7 days or 12 hours. All tokens from before this change were deleted once, through a tracked migration.
- **Workflow state:** stored in a `workflows` table with a status of `in_progress`, `completed`, `failed`, `cancelled` or `timed_out`, plus the current stage and any error. The UI reads it, a watchdog enforces a timeout for each stage, and a startup step cleans up workflows interrupted by a restart.
- **New tables:** `workflows`, `login_attempts`, `registration_attempts` and `schema_migrations`, plus `user_sessions.expires_at`.
- **New modules:** `src/auth_utils.py` (lockout, validation, client IP), `src/fallback.py` (fallback reports) and `src/quality.py` (a pure report-quality validator that can also be used as a production check).

### Testing and CI
- `requirements-dev.txt` and `pytest.ini`. `tests/conftest.py` provides a temporary database for each test, a `FakeMessageBus` replacing the AMQP broker (`MockConnection` stub in the pre-cleanup codebase; real `aio-pika` RabbitMQ in A1), mocked Groq and HTTP calls, and a block on all outbound network access.
- 117 initial hardening tests (expanded to 173+ offline unit tests + RabbitMQ integration tests after the credibility & hygiene cleanup), covering S, L, B, C, A, X, and P items plus orchestrator failure/timeout injection, multi-tenant isolation, path safety, and quality validation.
- In CI, `lint-and-test` originally ran flake8 and pytest; updated in P3/A1 to run `ruff check .`, `bandit -r src -ll`, `pytest -q --cov=src --cov=async_main --cov-fail-under=75`, and a separate `integration-rabbitmq` job with a RabbitMQ service container.
- Integration tests (`tests/integration/`) are marked `integration` and skipped by default; CI runs them against a RabbitMQ service container, including a full pipeline run across seven separately connected agents (`test_pipeline_over_rabbitmq.py`).

### New environment variables
`INTERNAL_API_KEY` (required), `ALLOWED_CHAT_MODELS`, `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS`, `RABBITMQ_URL`, `GF_SECURITY_ADMIN_USER`, `GF_SECURITY_ADMIN_PASSWORD`, `DATABASE_URL`, `STAGE_TIMEOUT_{SEARCH,EXTRACTION,FACT_CHECK,SYNTHESIS,SAVE}`, `MAX_USER_CONCURRENT_WORKFLOWS`, `MAX_USER_WORKFLOWS_PER_HOUR`, `MAX_CONCURRENT_WORKFLOWS`, `STALE_WORKFLOW_MINUTES`, `{SEARCH,DOC,FACT,SYNTHESIS}_CACHE_TTL_HOURS` and `MAX_PDF_BYTES`. See [`.env.example`](../.env.example) and [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md).

## 5. Verification

| Check | Result |
|---|---|
| `pytest -q` on Python 3.14 (local) | 117 passed, 1 skipped (integration) |
| `pytest -q` on Python 3.11 (a rebuilt copy of the CI environment) | 117 passed, 1 skipped |
| `flake8 --select=E9,F63,F7,F82` on Python 3.11 | 0 issues |
| Separate review tests for B2 and B3 | Failed before the fix, pass after |
| `docker compose -f docker-compose.optimized.yml config` | Valid |
| Full Docker stack running locally, login in a browser, cookie behaviour behind HTTPS | **Not verified yet.** The Docker daemon wasn't running on the development machine. This is covered by the post-deploy checks in the runbook. |

## 6. Decisions and trade-offs

### Known limitations
- **Session cookie is not `HttpOnly`:** Streamlit does not support setting `HttpOnly` cookies directly from Python, so `sentinelarc_session` is read via `st.context.cookies` and written via a small JavaScript snippet (`Secure`, `SameSite=Strict`, TTL-scoped). Any XSS vulnerability in the frontend or embedded markdown could read the cookie.
- **Account lockout is per username:** Repeated failed login attempts lock out the targeted username for 15 minutes regardless of client IP, allowing a targeted denial-of-service against a known username.

- **Cookie mechanism:** cookies are read with `st.context.cookies` and set by a small JavaScript component. That means the cookie isn't `HttpOnly`, which Streamlit can't set itself, so an XSS bug could still steal it. It is `Secure` and `SameSite=Strict`, and expires.
- *(Updated in A2)* **`privileged: true` and CRIU removed from production:** During the initial audit, `privileged: true` stayed on `synapse-agents` for the experimental CRIU supervisor (`MockConnection`/stubbed MCP era). As part of **A2**, CRIU/Phantom Supervisor was removed from production Dockerfiles/Compose (`phantom-supervisor/` retained only as an unmaintained experimental prototype).
- **Lockout is per username:** anyone can lock out a specific user by repeatedly entering wrong passwords for 15 minutes. That was accepted as a trade-off for launch.
- **Stage timeouts** (search 30 s, extraction 90 s, synthesis 120 s, grounding check 90 s, save 30 s) are starting values. Adjust them using real latencies from the logs.
- **Compose uses `${VAR}` without `:?`**, so the config validates without a `.env` file. The API still refuses to start if `INTERNAL_API_KEY` or `RABBITMQ_URL` is missing.

## 7. Deployment runbook

The order matters. Pushing to `main` deploys automatically, and the agents container won't start without `INTERNAL_API_KEY`.

1. **On the server, back up the current database:**
   ```bash
   cd /home/opc/SentinelARC && mkdir -p backups && cp output/sentinelarc.db backups/manual_pre_hardening.db
   ```
2. **Create `/home/opc/SentinelARC/.env`** from `.env.example`. Generate `INTERNAL_API_KEY` with `openssl rand -hex 32`, set new RabbitMQ and Grafana credentials, and add the Groq and other API keys.
   - Grafana only reads `GF_SECURITY_ADMIN_PASSWORD` the first time it starts, and its existing `grafana_data` volume already holds the old password. After the deploy, reset it with `sudo docker exec synapse-grafana grafana cli admin reset-admin-password '<new password>'`.
   - RabbitMQ has no persistent volume, so its new credentials take effect when the container is recreated.
3. **Push:** `git push origin main`, then watch the GitHub Actions run (tests, then deploy).
4. **Post-deploy checks:**
   - Log in at `https://sentinel-arc.duckdns.org`. Everyone has to log in again, which is expected.
   - Run a research query, try the Stop button, and confirm the report appears.
   - Check from outside that only 443 (and 80 for the redirect) is reachable, and that 8000, 8501, 8001, 8002, 5672, 15672, 9090 and 3000 are closed.
5. **If the repository is public:** remove the old database from history with `git filter-repo --invert-paths --path output/sentinelarc.db` and force-push. Do this only after step 4 passes.
6. **Change every credential that was ever committed:** the RabbitMQ and Grafana passwords, and any API key that ever appeared in the repo.

**Rollback:** restore `backups/<latest>.db` to `data/sentinelarc.db`, then `git reset --hard <previous commit>` and `docker compose -f docker-compose.optimized.yml up -d --build`.

## 8. Remaining work (backlog)

- **Production monitoring (Phase 3 of the plan):** Grafana alerts for stuck workflows, error rate, Groq failures and RabbitMQ queue depth. Use `src/quality.py` as a scheduled check on newly generated reports.
- Move to `HttpOnly` cookies through a proxy-side auth layer.
- Boot the full Docker Compose stack in CI and drive one research request through the real containers.

## 9. Lessons learned

1. **Generated data never belongs in git.** One tracked SQLite file caused a credential leak *and* silent data loss on every deploy.
2. **`git reset --hard` deletes files that just stopped being tracked.** Untracking a file needs a migration step that runs *before* the reset, not after.
3. **A cloud firewall isn't a security boundary for Docker.** Don't publish ports you don't need, and bind anything optional to `127.0.0.1`.
4. **When state is persisted, plan for restarts.** Saving workflow state fixed the UI, but created rows that a restart leaves stuck. Any persisted `in_progress` state needs cleanup at startup.
5. **Defaults can hide failures.** A missing confidence value defaulting to 0.85 turned "nothing verified" into "verified".
6. **Review AI-written changes with your own tests.** The agent's 108 tests all passed, yet separate review tests still found 3 blockers.

## 10. Credibility & hygiene cleanup

Following the initial audit, a dedicated cleanup (`cleanup/credibility-and-hygiene`) eliminated mock/stub components that previously masqueraded as production features (including the `MockConnection` AMQP stub and placeholder MCP servers), wired real distributed workers, and tightened security and documentation honesty:

- **Correctness (`C1–C5`):**
  - **C1:** Removed mock MCP primary-tooling and filesystem servers (`src/mcp_servers/`), `mcp_schemas.py`, and their Compose/K8s/Docker assets; replaced `browse_and_extract` with SSRF-guarded `httpx` + `trafilatura` extraction (`src/web_fetch.py`), direct `ALLOWED_ROOTS` validation in `AsyncFileSaveAgent`, and a one-time DB migration (`c1_purge_mock_document_cache_v1`) purging placeholder `"This is extracted content from..."` cache rows.
  - **C2:** Fixed `streamlit_app.py` (`format_checksum_badge`) so the SHA-256 badge renders only when a real checksum digest exists.
  - **C3:** Replaced circular pre-synthesis fact-checking with a post-synthesis **Report Grounding Check** (`search -> extraction -> synthesis -> grounding_check -> save`), evaluating cited sentences strictly against their cited source text via Groq NLI (`ENTAILMENT` / `NEUTRAL` / `CONTRADICTION`), counting uncited sentences as `unsupported`, removing unfounded consensus/retry claims, and setting confidence to `None` when nothing could be checked.
  - **C4:** Renamed misleading terms across code, UI, and docs (`HyDE` -> **LLM query expansion**, `Cross-encoder reranking` -> **LLM relevance filter** sorted by `(is_anchor, citation_velocity)`, `Paywall bypass` -> **open-access full-text discovery (Unpaywall / CORE)**).
  - **C5:** Replaced hardcoded deepmind email with `CONTACT_EMAIL` and repo-derived `User-Agent`, skipping Unpaywall cleanly when `CONTACT_EMAIL` is unset.
- **Architecture Honesty (`A1–A5`):**
  - **A1:** Implemented real `aio-pika` RabbitMQ messaging (`sentinelarc.direct`, `sentinelarc.topic.*`, `sentinelarc.dlx` / `sentinelarc.dlq`, manual ACKs, QoS prefetch, reconnect backoff), persisted orchestrator workflow state in SQLite, added `python -m src.worker --agent <name>`, added per-agent Compose worker services, and added a RabbitMQ CI integration job.
  - **A2:** Removed CRIU/Phantom Supervisor binaries and `privileged: true` from production Dockerfiles/Compose; hardened `phantom-supervisor/` (`std::atomic`, checked `system()` exit codes) and marked it clearly as an experimental prototype.
  - **A3:** Removed Node 22, Playwright, Chromium, `pika`, `mcp`, `langchain-mcp-adapters`, and `langchain-openai` from images/requirements.
  - **A4:** Routed General AI chat through Groq (`ALLOWED_CHAT_MODELS` allowlist) with explicit UI/API error handling and removed the `ollama` binary/package.
  - **A5:** Moved unmaintained draft Kubernetes manifests from `k8s/` to `deploy/k8s-experimental/` with an explicit `README.md`.
- **Security Leftovers (`X1–X4`):**
  - **X1:** Deleted dead SSE/MCP client code (removing both `eval` calls) from `src/agents/async_base_agent.py`.
  - **X2:** Restricted `/general_chat` history items strictly to `"user"` and `"assistant"` roles (dropping `"system"`, `"report"`, and unknown roles).
  - **X3:** Wrapped every `sqlite3.connect` call in `src/` with `contextlib.closing` and verified clean execution under `pytest -q -W error::ResourceWarning`.
  - **X4:** Added explicit `Known limitations` covering non-`HttpOnly` Streamlit cookies and per-username lockout.
- **Repo Hygiene (`H1–H5`), Packaging/CI (`P1–P4`), & Docs (`D1–D2`):**
  - **H1–H5:** Removed dead scratch scripts/files, moved personal interview notes to gitignored `private-notes/`, wrote a clean Python `.gitignore`, renamed leftover Project Synapse references in SentinelARC runtime/scripts/manifests while preserving `LICENSE` (`Copyright (c) 2025 Yan Cotta`) and adding `Origins & Credits`, and updated `TODO.md`.
  - **P1–P4:** Unified root `requirements.txt` around `docker/requirements-*.txt` (`defusedxml`, `groq`, `trafilatura`, `pypdf`, `bcrypt==4.1.2`), added `src/` to `docker/streamlit.Dockerfile` and split source bind mounts into `docker-compose.dev.yml`, enforced `ruff check .`, `bandit -r src -ll`, and `--cov-fail-under=75` in CI, migrated `@app.on_event("startup")` to FastAPI `lifespan`, and migrated `PyPDF2` to `pypdf`.
  - **D1–D2:** Rewrote `README.md` and synchronized `docs/` (`ARCHITECTURE.md`, `architecture_flow.md`, `API_REFERENCE.md`, `ACP_SPEC.md`, `ENVIRONMENT_VARIABLES.md`, `USER_GUIDE.md`, `PRODUCTION_DEPLOYMENT.md`, `CONTRIBUTING.md`, `SECURITY_AUDIT_AND_HARDENING.md`, `HARDENING_CHANGELOG.md`) while deleting obsolete `MCP_IN_DEPTH.md` and `line_by_line_explanation.md`.
