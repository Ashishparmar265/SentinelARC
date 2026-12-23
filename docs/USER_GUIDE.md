# SentinelARC User Guide

> **Dashboard Walkthrough**: Using the Streamlit web UI (`http://localhost:8501` locally or via Caddy HTTPS in production) to run multi-agent literature reviews, inspect post-synthesis grounding banners, chat with Groq models, and export reports.

---

## 1. Authentication & Sessions

1. Navigate to the Streamlit URL (`http://localhost:8501` in `docker-compose.yml`).
2. **Register** a username (`3–30` characters: letters, digits, `_`, `.`, `-`) and password (`>= 8` characters), or **Sign In** with an existing account.
   - Passwords are pre-hashed (`SHA-256` + `base64`) and hashed with `passlib`/`bcrypt`.
   - 5 failed sign-in attempts within 15 minutes temporarily lock out that username for 15 minutes.
3. Optional **Keep me signed in** sets a 7-day `sentinelarc_session` cookie (otherwise 12 hours).

---

## 2. Operating Modes

Select a mode in the sidebar:

### Mode A: Research AI (Distributed Swarm)
- Submits your prompt via `POST /research` to the FastAPI gateway, which queues `start_research` on RabbitMQ for the worker pipeline:
  1. **Search (`search`):** LLM query expansion, concurrent search across OpenAlex, Semantic Scholar, arXiv, PubMed, and Crossref, citation-velocity anchor detection, 1-hop lineage, and LLM relevance filtering.
  2. **Extraction (`extraction`):** Native `pypdf` PDF parsing (20 MB cap), Unpaywall OA lookup (when `CONTACT_EMAIL` is set), SSRF-guarded `httpx` + `trafilatura` HTML fetch, CORE OA discovery, IMRAD segmentation, and benchmark regex extraction.
  3. **Synthesis (`synthesis`):** Comparative Technical Matrix table + 5-part survey with inline clickable citations `[Paper Title](URL)` via Groq (with deterministic fallback when LLMs fail).
  4. **Grounding Check (`grounding_check`):** Splits synthesized report sentences, marks uncited assertions `unsupported`, and evaluates cited claims against their cited source text via NLI (`ENTAILMENT` / `NEUTRAL` / `CONTRADICTION`).
  5. **Save (`save`):** Atomically writes `.md`, `.meta.json`, and escaped `.html` to `output/reports/{user_id}/` and registers the report in SQLite.
- Live progress updates track the persisted `workflows` table stage (`Search -> Extraction -> Synthesis -> Grounding -> Save`). Clicking **Stop Search** marks the workflow `cancelled` in SQLite.

### Mode B: General AI (Groq Chat)
- Streams direct conversational responses from Groq via `POST /general_chat` using models allowed by `ALLOWED_CHAT_MODELS`.
- Only `user` and `assistant` turns from session history are sent to the model. If `GROQ_API_KEY` is missing or the selected model is unavailable, an inline error banner is shown without crashing the session.

---

## 3. Inspecting & Exporting Reports

- **Report Grounding Check Banner:** Displays `GROUNDED`, `PARTIALLY GROUNDED`, `NOT GROUNDED`, `CONTRADICTIONS DETECTED`, or `UNVERIFIED` alongside **Support Rate** (share of checked claims entailed by their cited source), **Grounding Confidence** (mean NLI confidence, or `Unverified` when nothing could be checked), and exact `supported` / `uncited` / `contradicted` counts.
- **Comparative Technical Matrix:** Shows whether full text or abstract only (`📄 Full Text` vs `📝 Abstract`) was retrieved for each paper.
- **Integrity Badge:** Displays the first 12 hex characters of the real `SHA-256` checksum read from `.meta.json` when available (no badge is shown if `checksum` is absent).
- **Exports:** Download Markdown (`.md`), standalone HTML (`.html`), JSON sidecar metadata (`.meta.json`), or a formatted PDF (`reportlab`) directly from the report toolbar.
