import html
import json
import os
import re
import time
import uuid
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
import streamlit as st
import streamlit.components.v1 as components

from src.auth_utils import authenticate_user, extract_client_ip, register_user
from src.database import Report, SessionLocal, Workflow, init_db
from src.session_utils import (
    DEFAULT_SESSION_TTL_SECONDS,
    REMEMBER_ME_TTL_SECONDS,
    create_session,
    delete_session,
    verify_session,
)

# Initialize database tables
init_db()

API_URL = os.getenv("SYNAPSE_API_URL", "http://localhost:8000")
REPORTS_DIR = Path("output/reports")
SESSION_COOKIE_NAME = "sentinelarc_session"

STAGE_ORDER = ["search", "extraction", "synthesis", "grounding_check", "save"]
STAGE_LABELS = {
    "search": "LLM Query Expansion & Multi-Source Search",
    "extraction": "Document Stream Extraction & Open-Access Full-Text Discovery (Unpaywall / CORE)",
    "synthesis": "Literature Synthesis",
    "grounding_check": "Report Grounding Check",
    "save": "Atomic Persistence & Report Export",
    "completed": "Completed",
}
TERMINAL_STATUSES = {"completed", "failed", "timed_out", "cancelled"}


def format_checksum_badge(checksum: str | None) -> str:
    """Return checksum badge HTML only when a real checksum exists."""
    if not isinstance(checksum, str):
        return ""
    cleaned = checksum.strip()
    if not cleaned:
        return ""
    safe_prefix = html.escape(cleaned[:12], quote=True)
    return f'<span class="meta-tag checksum-badge">🔒 SHA-256: {safe_prefix}...</span>'


def compute_stepper_state(stage: str | None, status: str | None) -> dict[str, Any]:
    """Compute stepper CSS classes and polling state from persisted workflow stage and status."""
    norm_status = (status or "in_progress").lower()
    norm_stage = (stage or "search").lower()
    is_terminal = norm_status in TERMINAL_STATUSES

    if norm_stage == "completed" or norm_status == "completed":
        return {
            "active_index": len(STAGE_ORDER) - 1,
            "step_classes": ["step-done"] * len(STAGE_ORDER),
            "stage_label": STAGE_LABELS["completed"],
            "is_terminal": True,
            "should_poll": False,
        }

    try:
        idx = STAGE_ORDER.index(norm_stage)
    except ValueError:
        idx = 0

    step_classes = []
    for i in range(len(STAGE_ORDER)):
        if i < idx:
            step_classes.append("step-done")
        elif i == idx:
            step_classes.append("step-active" if norm_status == "in_progress" else "step-pending")
        else:
            step_classes.append("step-pending")

    return {
        "active_index": idx,
        "step_classes": step_classes,
        "stage_label": STAGE_LABELS.get(norm_stage, norm_stage.title()),
        "is_terminal": is_terminal,
        "should_poll": norm_status == "in_progress",
    }


def get_workflow_progress(user_id: int, task_id: str | None = None) -> dict[str, Any] | None:
    """Fetch persisted workflow stage, status, and error scoped to user_id."""
    if not user_id:
        return None
    db = SessionLocal()
    try:
        q = db.query(Workflow).filter(Workflow.user_id == user_id)
        if task_id:
            q = q.filter(Workflow.task_id == task_id)
        else:
            q = q.order_by(Workflow.created_at.desc())
        row = q.first()
        if not row:
            return None
        return {
            "task_id": row.task_id,
            "user_id": row.user_id,
            "query": row.query,
            "status": row.status,
            "stage": row.stage,
            "error": row.error,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    finally:
        db.close()


def get_active_in_progress_workflow(user_id: int) -> dict[str, Any] | None:
    """Return the latest in_progress workflow for user_id, if any."""
    if not user_id:
        return None
    db = SessionLocal()
    try:
        row = (
            db.query(Workflow)
            .filter(Workflow.user_id == user_id, Workflow.status == "in_progress")
            .order_by(Workflow.created_at.desc())
            .first()
        )
        if not row:
            return None
        return {
            "task_id": row.task_id,
            "status": row.status,
            "stage": row.stage,
            "error": row.error,
            "created_at": row.created_at,
        }
    finally:
        db.close()


def get_session_cookie() -> str | None:
    """Read the session token cookie from Streamlit request context."""
    try:
        cookies = getattr(st.context, "cookies", None)
        if cookies:
            return cookies.get(SESSION_COOKIE_NAME)
    except Exception:
        pass
    return None


def build_set_session_cookie_html(token: str, max_age: int) -> str:
    """Build minimal JS snippet setting a Secure, SameSite=Strict session cookie."""
    encoded = quote(token, safe="")
    cookie_val = (
        f"{SESSION_COOKIE_NAME}={encoded}; Path=/; Max-Age={int(max_age)}; "
        f"Secure; SameSite=Strict"
    )
    return (
        "<script>(function(){"
        f"var c = {json.dumps(cookie_val)};"
        "try{window.parent.document.cookie=c;}catch(e){document.cookie=c;}"
        "})();</script>"
    )


def build_clear_session_cookie_html() -> str:
    """Build minimal JS snippet clearing the session cookie."""
    cookie_val = (
        f"{SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; "
        f"Expires=Thu, 01 Jan 1970 00:00:00 GMT; Secure; SameSite=Strict"
    )
    return (
        "<script>(function(){"
        f"var c = {json.dumps(cookie_val)};"
        "try{window.parent.document.cookie=c;}catch(e){document.cookie=c;}"
        "})();</script>"
    )


def _flush_pending_cookie_script():
    html_snippet = st.session_state.pop("_pending_cookie_html", None)
    if html_snippet:
        components.html(html_snippet, height=0, width=0)


def show_login_page():
    st.markdown(
        """
        <style>
          .login-container {
            max-width: 440px;
            margin: 60px auto;
            background: #ffffff;
            padding: 36px 32px;
            border-radius: 16px;
            box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.08), 0 8px 10px -6px rgba(0, 0, 0, 0.05);
            border: 1px solid #e2e8f0;
          }
          .login-brand {
            text-align: center;
            margin-bottom: 24px;
          }
          .login-brand h1 {
            font-size: 26px;
            font-weight: 700;
            color: #0f172a;
            margin: 0;
            letter-spacing: -0.02em;
          }
          .login-brand p {
            font-size: 13px;
            color: #64748b;
            margin: 6px 0 0 0;
          }
        </style>
        <div class="login-container">
          <div class="login-brand">
            <h1>SentinelARC</h1>
            <p>Autonomous Academic Research & Synthesis Engine</p>
          </div>
        </div>
        """,
        unsafe_allow_html=True
    )

    col1, col2, col3 = st.columns([1, 1.8, 1])
    with col2:
        tab_login, tab_register = st.tabs(["🔐 Sign In", "✨ Register Profile"])

        with tab_login:
            with st.form("login_form"):
                username = st.text_input("Username", placeholder="e.g. researcher").strip()
                password = st.text_input("Password", type="password", placeholder="••••••••")
                remember_me = st.checkbox("Keep me signed in", value=True)
                submit = st.form_submit_button("Sign In", use_container_width=True, type="primary")

                if submit:
                    if not username or not password:
                        st.error("Please enter both username and password.")
                    else:
                        user_info, auth_error = authenticate_user(username, password)
                        if user_info:
                            # Completely clear previous user's session state to prevent cross-account data leaks
                            for k in list(st.session_state.keys()):
                                del st.session_state[k]

                            st.session_state["authenticated"] = True
                            st.session_state["user_id"] = user_info["id"]
                            st.session_state["username"] = user_info["username"]
                            st.session_state["_authenticated_user_id"] = user_info["id"]
                            st.session_state["chat_history"] = []
                            st.session_state["shown_reports"] = set()
                            st.session_state["history_initialized"] = False

                            token = create_session(user_info["id"], remember_me=remember_me)
                            max_age = REMEMBER_ME_TTL_SECONDS if remember_me else DEFAULT_SESSION_TTL_SECONDS
                            st.session_state["session_token"] = token
                            st.session_state["_pending_cookie_html"] = build_set_session_cookie_html(token, max_age)

                            st.toast("👋 Welcome back to SentinelARC!")
                            st.rerun()
                        else:
                            st.error(auth_error or "Invalid username or password.")

        with tab_register:
            with st.form("register_form"):
                reg_username = st.text_input("Choose Username", placeholder="e.g. ashish").strip()
                reg_password = st.text_input("Choose Password", type="password", placeholder="••••••••")
                reg_submit = st.form_submit_button("Create Profile", use_container_width=True, type="primary")

                if reg_submit:
                    if not reg_username or not reg_password:
                        st.error("Please fill out all fields.")
                    else:
                        try:
                            headers = getattr(st.context, "headers", None)
                        except Exception:
                            headers = None
                        client_ip = extract_client_ip(headers)
                        ok, msg = register_user(reg_username, reg_password, client_ip=client_ip)
                        if ok:
                            st.success(msg)
                        else:
                            st.error(msg)


def cancel_workflow(user_id: int, task_id: str | None = None) -> bool:
    """Mark an active workflow as cancelled in the database (scoped to user_id)."""
    if not user_id:
        return False
    db = SessionLocal()
    try:
        q = db.query(Workflow).filter(Workflow.user_id == user_id)
        if task_id:
            q = q.filter(Workflow.task_id == task_id)
        else:
            q = q.filter(Workflow.status == "in_progress").order_by(Workflow.created_at.desc())
        row = q.first()
        if not row:
            return False
        if row.status not in TERMINAL_STATUSES:
            row.status = "cancelled"
            row.stage = "cancelled"
            row.error = "Cancelled by user"
            row.updated_at = datetime.now(UTC)
            db.commit()
        return True
    finally:
        db.close()


def _internal_api_headers() -> dict[str, str]:
    api_key = os.getenv("INTERNAL_API_KEY", "").strip()
    return {"X-Internal-Key": api_key} if api_key else {}


def _extract_error_detail(resp: requests.Response) -> str:
    """Extract a readable error detail from a FastAPI error response without leaking stack traces."""
    try:
        detail = resp.json().get("detail")
        if detail:
            return str(detail)
    except Exception:
        pass
    return (resp.text or "").strip() or f"HTTP {resp.status_code}"


def trigger_research(query: str, user_id: int) -> dict:
    """Call the FastAPI /research endpoint."""
    task_id = f"task_{user_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    payload = {"query": query, "user_id": user_id, "task_id": task_id}
    resp = requests.post(
        f"{API_URL}/research",
        json=payload,
        headers=_internal_api_headers(),
        timeout=(5, None),
    )
    if resp.status_code >= 400:
        detail = _extract_error_detail(resp)
        raise RuntimeError(detail or f"Research request rejected (HTTP {resp.status_code})")
    return resp.json()


def trigger_general_ai(query: str, model: str, chat_history: list, user_id: int):
    """Call the FastAPI /general_chat endpoint with streaming support."""
    payload = {
        "query": query,
        "model": model,
        "history": chat_history,
        "user_id": user_id
    }
    with requests.post(
        f"{API_URL}/general_chat",
        json=payload,
        headers=_internal_api_headers(),
        stream=True,
        timeout=(10, None),
    ) as resp:
        if resp.status_code >= 400:
            raise RuntimeError(_extract_error_detail(resp))
        for chunk in resp.iter_content(chunk_size=None, decode_unicode=True):
            if chunk:
                yield chunk


def list_reports(user_id: int):
    """Return report files sorted by modified time (newest first)."""
    if not user_id:
        return []

    user_dir = REPORTS_DIR / str(user_id)
    if not user_dir.exists():
        return []

    files = sorted(
        user_dir.glob("research_report_*.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return files


def list_user_reports_from_db(user_id: int):
    """Return report metadata tuples from SQLite strictly scoped to user_id."""
    if not user_id:
        return []
    db = SessionLocal()
    try:
        rows = (
            db.query(Report)
            .filter(Report.user_id == user_id)
            .order_by(Report.created_at.asc())
            .all()
        )
        return [(r.id, r.query, r.file_path, r.created_at) for r in rows]
    finally:
        db.close()


def read_report(path: Path, user_id: int | None = None, reports_dir: Path = REPORTS_DIR) -> str:
    try:
        resolved = Path(path).resolve()
        if user_id is not None:
            user_root = (reports_dir / str(user_id)).resolve()
            if not resolved.is_relative_to(user_root):
                raise PermissionError("Access denied: report does not belong to the active user.")
        return resolved.read_text(encoding="utf-8")
    except PermissionError:
        raise
    except Exception as e:
        return f"Failed to read report: {e}"


def extract_paper_links(markdown_content: str) -> list[dict[str, str]]:
    """Extract paper links from a generated report."""
    if not markdown_content:
        return []

    found: dict[str, dict[str, str]] = {}
    inline_link_pattern = re.compile(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        flags=re.IGNORECASE,
    )
    for m in inline_link_pattern.finditer(markdown_content):
        title = (m.group(1) or "").strip()
        url = (m.group(2) or "").strip()
        if not url or not url.lower().startswith("http"):
            continue
        is_pdf = url.lower().split("?", 1)[0].endswith(".pdf")

        if url not in found:
            found[url] = {"title": title or Path(url).name, "url": url, "is_pdf": str(is_pdf)}

    papers = list(found.values())
    papers.sort(key=lambda x: (x["title"].lower(), x["url"].lower()))
    return papers


def extract_paper_pdf_links(markdown_content: str) -> list[dict[str, str]]:
    """Extract unique PDF URLs from a generated report."""
    papers = extract_paper_links(markdown_content)
    return [
        {"title": p.get("title", "Paper"), "url": p.get("url", "")}
        for p in papers
        if str(p.get("is_pdf", "")).lower() == "true"
    ]


def markdown_to_plain_text(markdown_content: str) -> str:
    """Best-effort Markdown -> plain text conversion for embedding into a PDF."""
    if not markdown_content:
        return ""
    text = markdown_content
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"!\[([^\]]*)\]\((https?://[^)]+)\)", r"\1", text)
    text = text.replace("**", "").replace("__", "").replace("*", "").replace("_", "")
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*•]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*---\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def build_summary_pdf_bytes(markdown_content: str, report_title: str) -> bytes:
    """Build a styled PDF from the report text using reportlab."""
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.pdfgen import canvas
    except Exception as e:
        raise RuntimeError("PDF generation requires reportlab.") from e

    plain = markdown_to_plain_text(markdown_content)
    if not plain:
        plain = "No report content available."

    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    margin_x = 48
    margin_y = 48
    line_height = 13
    y = height - margin_y

    def new_page():
        nonlocal y
        c.showPage()
        y = height - margin_y

    # Header / Title
    c.setFont("Helvetica-Bold", 14)
    c.drawString(margin_x, y, report_title[:100])
    y -= line_height * 1.8
    c.setFont("Helvetica", 10)
    max_width = width - (margin_x * 2)

    def wrap_line(s: str) -> list[str]:
        words = s.split()
        lines: list[str] = []
        cur = ""
        for w in words:
            candidate = f"{cur} {w}".strip()
            if stringWidth(candidate, "Helvetica", 10) <= max_width:
                cur = candidate
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines or [s]

    paragraphs = plain.split("\n\n")
    for para in paragraphs:
        if not para.strip():
            y -= line_height * 0.6
            continue
        wrapped = wrap_line(para.replace("\n", " ").strip())
        for line in wrapped:
            if y < margin_y + line_height:
                new_page()
                c.setFont("Helvetica", 10)
            c.drawString(margin_x, y, line[:1400])
            y -= line_height
        y -= line_height * 0.4

    c.save()
    return buffer.getvalue()


def _all_report_paths(all_reports: list[tuple[Any, str, str, Any]]) -> set[str]:
    return {fpath for _rep_id, _query, fpath, _created_at in all_reports if fpath}


def start_new_chat(state: Any, all_reports: list[tuple[Any, str, str, Any]]) -> None:
    """Reset the active chat while marking existing reports as seen so reruns stay empty."""
    state["active_report_id"] = None
    state["chat_history"] = []
    state["shown_reports"] = _all_report_paths(all_reports)
    state["history_initialized"] = True


def select_report_in_chat(
    state: Any,
    rep_id: Any,
    query: str,
    fpath: str,
    all_reports: list[tuple[Any, str, str, Any]],
) -> None:
    """Focus chat on one historical report while marking all existing reports as seen."""
    state["active_report_id"] = rep_id
    state["chat_history"] = [
        {"type": "user", "content": f"Research: {query}"},
        {"type": "report", "path": fpath},
    ]
    state["shown_reports"] = _all_report_paths(all_reports)
    state["history_initialized"] = True


def sync_chat_history(state: Any, all_reports: list[tuple[Any, str, str, Any]]) -> bool:
    """
    Populate initial chat history once, then append only newly saved unseen reports.
    Returns True if new reports were appended on this cycle.
    """
    if "chat_history" not in state:
        state["chat_history"] = []

    if not state.get("history_initialized"):
        history: list[dict[str, Any]] = []
        shown: set[str] = set()
        for _rep_id, query, fpath, _created_at in all_reports:
            if fpath and fpath in shown:
                continue
            history.append({"type": "user", "content": f"Research: {query}"})
            history.append({"type": "report", "path": fpath})
            if fpath:
                shown.add(fpath)
        state["chat_history"] = history
        state["shown_reports"] = shown
        state["history_initialized"] = True
        return False

    if "shown_reports" not in state:
        state["shown_reports"] = {
            item.get("path") for item in state["chat_history"] if item.get("path")
        }

    new_report_found = False
    for _rep_id, query, fpath, _created_at in all_reports:
        if fpath not in state["shown_reports"]:
            state["chat_history"].append({"type": "user", "content": f"Research: {query}"})
            state["chat_history"].append({"type": "report", "path": fpath})
            if fpath:
                state["shown_reports"].add(fpath)
            new_report_found = True

    return new_report_found


def extract_summary_from_report(markdown_content: str) -> str:
    """Return markdown report content stripped of trailing white spaces."""
    if not markdown_content:
        return ""
    return markdown_content.strip()


def delete_report(
    report_id: int,
    file_path: str,
    user_id: int,
    reports_dir: Path = REPORTS_DIR,
) -> bool:
    """Delete report from SQLite database and associated files on disk ONLY if owned by user_id."""
    if not user_id or not report_id:
        return False

    owned_file_path: str | None = None
    db = SessionLocal()
    try:
        rep = db.query(Report).filter(Report.id == report_id, Report.user_id == user_id).first()
        if not rep:
            return False
        owned_file_path = rep.file_path
        db.delete(rep)
        db.commit()
    except Exception as e:
        print(f"Error deleting report row: {e}")
        return False
    finally:
        db.close()

    # Remove associated files strictly within the owning user's report directory
    user_root = (reports_dir / str(user_id)).resolve()
    p = Path(owned_file_path)
    for ext in [".md", ".html", ".meta.json"]:
        target = p.with_suffix(ext)
        try:
            resolved_target = target.resolve()
            if not resolved_target.is_relative_to(user_root):
                continue
            if resolved_target.exists():
                resolved_target.unlink()
        except OSError:
            pass
    return True


def _backfill_reports_from_disk(user_id: int, reports_dir: Path = REPORTS_DIR) -> int:
    """Scan on-disk report files for user_id and register any missing from DB using .meta.json sidecar."""
    if not user_id:
        return 0
    user_dir = reports_dir / str(user_id)
    if not user_dir.exists():
        return 0
    db = SessionLocal()
    added = 0
    try:
        existing_paths = {r.file_path for r in db.query(Report).filter(Report.user_id == user_id).all()}
        for f in user_dir.glob("research_report_*.md"):
            fp = str(f)
            if fp in existing_paths:
                continue
            query_val = "(unknown query)"
            meta_file = f.with_suffix(".meta.json")
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(meta, dict) and isinstance(meta.get("query"), str) and meta["query"].strip():
                        query_val = meta["query"].strip()
                except Exception:
                    pass
            db.add(Report(user_id=user_id, file_path=fp, query=query_val))
            added += 1
        db.commit()
    finally:
        db.close()
    return added


def main():
    st.set_page_config(
        page_title="SentinelARC — Academic Swarm Dashboard",
        page_icon="⚡",
        layout="wide",
        initial_sidebar_state="expanded"
    )

    # Check for existing session token in request cookie
    skip_cookie_once = st.session_state.pop("_skip_cookie_once", False)
    if not st.session_state.get("authenticated") and not skip_cookie_once:
        session_token = get_session_cookie()
        if session_token:
            user_info = verify_session(session_token)
            if user_info:
                # Wipe any residual session state
                for k in list(st.session_state.keys()):
                    if k != "_pending_cookie_html":
                        del st.session_state[k]
                st.session_state["authenticated"] = True
                st.session_state["user_id"] = user_info["id"]
                st.session_state["username"] = user_info["username"]
                st.session_state["_authenticated_user_id"] = user_info["id"]
                st.session_state["session_token"] = session_token
                st.session_state["chat_history"] = []
                st.session_state["shown_reports"] = set()
                st.session_state["history_initialized"] = False
            else:
                st.session_state["_pending_cookie_html"] = build_clear_session_cookie_html()

    # Modern SaaS CSS Design
    st.markdown(
        """
        <style>
          @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');

          /* Base Typography & Background */
          html, body, [class*="css"] {
            font-family: 'Inter', sans-serif !important;
            background-color: #f8fafc;
            color: #0f172a;
          }
          code, pre {
            font-family: 'JetBrains Mono', monospace !important;
          }

          /* Hide Streamlit top header and footer */
          #MainMenu { visibility: hidden; }
          footer { visibility: hidden; }
          header { visibility: hidden; }

          /* Sidebar Styling */
          section[data-testid="stSidebar"] {
            background-color: #ffffff;
            border-right: 1px solid #e2e8f0;
            box-shadow: 2px 0 12px rgba(0,0,0,0.02);
            min-width: 280px !important;
          }

          /* Top Bar Container */
          .sentinel-top-bar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 12px 18px;
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 12px;
            margin-bottom: 24px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.02);
          }
          .brand-title {
            font-size: 18px;
            font-weight: 700;
            color: #0f172a;
            letter-spacing: -0.02em;
          }
          .status-badge {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: #ecfdf5;
            color: #059669;
            font-size: 12px;
            font-weight: 600;
            padding: 3px 10px;
            border-radius: 20px;
            border: 1px solid #a7f3d0;
            margin-left: 12px;
          }
          .sources-strip {
            font-size: 12px;
            color: #64748b;
            display: inline-block;
            margin-left: 14px;
          }

          /* Prompt chips */
          .chip-container {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
            margin: 10px 0 20px 0;
          }

          /* Swarm Live Stepper */
          .stepper-box {
            background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
            border-radius: 12px;
            padding: 20px 24px;
            color: white;
            margin-bottom: 24px;
            box-shadow: 0 4px 15px rgba(15, 23, 42, 0.15);
          }
          .stepper-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 16px;
          }
          .stepper-title {
            font-size: 15px;
            font-weight: 600;
            color: #f8fafc;
          }
          .stepper-steps {
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            gap: 8px;
          }
          .step-pill {
            padding: 8px 10px;
            border-radius: 8px;
            font-size: 11px;
            font-weight: 500;
            text-align: center;
          }
          .step-done {
            background: rgba(16, 185, 129, 0.2);
            color: #34d399;
            border: 1px solid rgba(16, 185, 129, 0.4);
          }
          .step-active {
            background: rgba(59, 130, 246, 0.25);
            color: #93c5fd;
            border: 1px solid #3b82f6;
            animation: pulse-ring 1.5s infinite;
          }
          .step-pending {
            background: rgba(255, 255, 255, 0.05);
            color: #94a3b8;
            border: 1px solid rgba(255, 255, 255, 0.1);
          }
          @keyframes pulse-ring {
            0% { box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.4); }
            70% { box-shadow: 0 0 0 6px rgba(59, 130, 246, 0); }
            100% { box-shadow: 0 0 0 0 rgba(59, 130, 246, 0); }
          }

          /* Paper Card in Sources tab */
          .paper-card {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 14px 16px;
            margin-bottom: 10px;
            transition: all 0.2s ease;
          }
          .paper-card:hover {
            border-color: #cbd5e1;
            box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05);
          }
          .paper-title {
            font-weight: 600;
            font-size: 14px;
            color: #1e293b;
            margin-bottom: 4px;
          }

          /* Metadata Badge Tags */
          .meta-tag {
            display: inline-block;
            padding: 3px 8px;
            background: #f1f5f9;
            border-radius: 6px;
            font-size: 11px;
            color: #475569;
            margin-right: 6px;
            border: 1px solid #e2e8f0;
          }
          .checksum-badge {
            background: #eff6ff;
            color: #2563eb;
            border: 1px solid #bfdbfe;
            font-family: monospace;
          }
        </style>
        """,
        unsafe_allow_html=True
    )

    if not st.session_state.get("authenticated"):
        _flush_pending_cookie_script()
        show_login_page()
        return

    _flush_pending_cookie_script()

    user_id = st.session_state.get("user_id")
    username = st.session_state.get("username", "User")

    # ── Multi-Tenant Session Isolation Guard ────────────────────────────
    # If the active user has changed or was never initialized in this session,
    # strictly purge all previous user-specific state to prevent cross-account leaks!
    if st.session_state.get("_authenticated_user_id") != user_id:
        st.session_state["_authenticated_user_id"] = user_id
        st.session_state["chat_history"] = []
        st.session_state["shown_reports"] = set()
        st.session_state["history_initialized"] = False
        st.session_state["active_report_id"] = None
        st.session_state["last_query"] = None
        st.session_state["_backfilled"] = False
        st.session_state["is_researching"] = False
        st.session_state["poll_count"] = 0

    # ── Database Helpers ────────────────────────────────────────────────
    if st.session_state.get("is_researching") or not st.session_state.get("_backfilled"):
        _backfill_reports_from_disk(user_id)
        st.session_state["_backfilled"] = True

    def _load_all_reports():
        return list_user_reports_from_db(user_id)

    all_reports = _load_all_reports()

    # ── TOP BAR (User info & Swarm status) ──────────────────────────────
    top_col1, top_col2 = st.columns([0.75, 0.25])
    with top_col1:
        st.markdown(
            """
            <div class="sentinel-top-bar">
              <div>
                <span class="brand-title">⚡ SentinelARC</span>
                <span class="status-badge">● Swarm Active</span>
                <span class="sources-strip">📚 Sources: OpenAlex • arXiv • PubMed • Crossref • Semantic Scholar</span>
              </div>
            </div>
            """,
            unsafe_allow_html=True
        )
    with top_col2:
        user_c1, user_c2 = st.columns([0.65, 0.35])
        with user_c1:
            st.markdown(
                f"<div style='padding-top: 18px; text-align: right;'>👤 <strong>{username}</strong></div>",
                unsafe_allow_html=True,
            )
        with user_c2:
            st.markdown("<div style='padding-top: 10px;'>", unsafe_allow_html=True)
            if st.button("Sign Out", key="btn_signout", use_container_width=True):
                session_token = get_session_cookie() or st.session_state.get("session_token")
                if session_token:
                    delete_session(session_token)
                # Completely wipe all session state to prevent state leaking to next user
                for k in list(st.session_state.keys()):
                    del st.session_state[k]
                st.session_state["_pending_cookie_html"] = build_clear_session_cookie_html()
                st.session_state["_skip_cookie_once"] = True
                st.rerun()
            st.markdown("</div>", unsafe_allow_html=True)

    # ── SIDEBAR (Chat History & Control Center) ─────────────────────────
    with st.sidebar:
        st.markdown(
            """
            <div style="background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
                        padding: 16px; border-radius: 12px; color: white; margin-bottom: 12px;">
              <h3 style="color: white !important; margin: 0 0 4px 0; font-size: 18px;">SentinelARC Swarm</h3>
              <p style="color: #94a3b8; font-size: 11px; margin: 0;">Multi-Agent Synthesis Engine</p>
            </div>
            """,
            unsafe_allow_html=True
        )

        if st.button("＋ New Research Query", use_container_width=True, key="btn_new_chat", type="primary"):
            start_new_chat(st.session_state, all_reports)
            st.rerun()

        st.markdown("#### 🗂 Research History")
        if not all_reports:
            st.caption("No reports yet. Submit your first research query!")
        else:
            search_filter = st.text_input(
                "Filter history",
                placeholder="🔍 Filter reports...",
                label_visibility="collapsed",
                key="search_filter",
            )
            for rep_id, query, fpath, created_at in reversed(all_reports):
                if search_filter and search_filter.lower() not in query.lower():
                    continue

                is_active = st.session_state.get("active_report_id") == rep_id
                btn_style = "primary" if is_active else "secondary"
                time_str = created_at.strftime("%b %d, %H:%M") if created_at else ""
                short_query = query[:28] + ("…" if len(query) > 28 else "")

                col_btn, col_del = st.columns([0.82, 0.18])
                with col_btn:
                    if st.button(
                        f"{short_query}\n_{time_str}_",
                        key=f"chat_{rep_id}",
                        use_container_width=True,
                        type=btn_style,
                    ):
                        select_report_in_chat(st.session_state, rep_id, query, fpath, all_reports)
                        st.rerun()
                with col_del:
                    if st.button("🗑️", key=f"del_{rep_id}", help="Delete report", use_container_width=True):
                        delete_report(rep_id, fpath, user_id)
                        st.toast("🗑️ Report removed.")
                        st.rerun()

        st.markdown("---")
        with st.container(border=True):
            st.markdown("##### 🛠️ Control Center")
            if "mode" not in st.session_state:
                saved_mode = st.query_params.get("mode", "research")
                st.session_state["mode"] = "General AI" if saved_mode == "general" else "Research AI"

            current_is_general = st.session_state.get("mode") == "General AI"
            mode = st.radio(
                "**Intelligence Mode**",
                ["Research AI Swarm", "General AI Chat"],
                index=1 if current_is_general else 0,
                key="sidebar_mode_toggle"
            )
            new_mode = "General AI" if "General AI" in mode else "Research AI"
            if new_mode != st.session_state.get("mode"):
                st.session_state["mode"] = new_mode
                st.query_params["mode"] = "general" if new_mode == "General AI" else "research"
                st.rerun()

            if st.session_state.get("mode") == "General AI":
                default_models = "qwen/qwen3.8-27b,openai/gpt-oss-20b,openai/gpt-oss-120b"
                allowed_models = [
                    m.strip()
                    for m in os.getenv("ALLOWED_CHAT_MODELS", default_models).split(",")
                    if m.strip()
                ] or ["qwen/qwen3.8-27b"]
                st.session_state["ai_model"] = st.selectbox(
                    "**Model Selection**",
                    allowed_models
                )
            else:
                st.caption("⚡ Swarm Pipeline: Search ➔ Extraction ➔ Synthesis ➔ Grounding Check ➔ Save")

    # ── Chat & Report History Initialization & Live Report Sync ──────────
    # Check for active in_progress workflow in DB
    if not st.session_state.get("is_researching"):
        active_wf = get_active_in_progress_workflow(user_id)
        if active_wf:
            st.session_state["is_researching"] = True
            st.session_state["active_task_id"] = active_wf["task_id"]
            st.session_state["poll_count"] = 0

    new_report_found = sync_chat_history(st.session_state, all_reports)
    if new_report_found:
        if st.session_state.get("is_researching"):
            wf = get_workflow_progress(user_id, st.session_state.get("active_task_id"))
            if not wf or wf["status"] in TERMINAL_STATUSES:
                st.session_state["is_researching"] = False
                st.session_state["active_task_id"] = None
                if wf and wf["status"] in ("failed", "timed_out"):
                    st.session_state["last_workflow_error"] = (
                        f"Research {wf['status'].replace('_', ' ')}: {wf.get('error') or 'Unknown error'}"
                    )
                else:
                    st.toast("🎉 Research complete! Synthesized report loaded below.")
        st.rerun()

    if st.session_state.get("last_workflow_error"):
        st.error(st.session_state["last_workflow_error"])

    # ── TOP SEARCH INPUT ───────────────────────────────────────────────
    initial_text = st.session_state.pop("pending_query", "")
    search_prompt = st.text_input(
        "🔍 Search literature or ask SentinelARC...",
        value=initial_text,
        placeholder="Enter academic topic, paper claim, or research question...",
        key="top_search_input"
    )

    if search_prompt and search_prompt.strip() != st.session_state.get("last_query"):
        prompt = search_prompt.strip()
        st.session_state["last_query"] = prompt
        st.session_state["chat_history"].append({"type": "user", "content": prompt})

        if st.session_state.get("mode") == "General AI":
            st.session_state["chat_history"].append({"type": "assistant", "content": ""})
            placeholder = st.empty()
            full_resp = ""
            selected_model = st.session_state.get("ai_model", "qwen/qwen3.8-27b")
            try:
                for chunk in trigger_general_ai(
                    prompt,
                    selected_model,
                    st.session_state["chat_history"][:-1],
                    user_id,
                ):
                    full_resp += chunk
                    placeholder.markdown(full_resp + "▌")
                st.session_state["chat_history"][-1]["content"] = full_resp
                placeholder.markdown(full_resp)
                st.rerun()
            except Exception as e:
                if (
                    st.session_state.get("chat_history")
                    and st.session_state["chat_history"][-1].get("type") == "assistant"
                    and not st.session_state["chat_history"][-1].get("content")
                ):
                    st.session_state["chat_history"].pop()
                placeholder.empty()
                st.error(f"General AI chat unavailable: {e}")
        else:
            try:
                st.session_state.pop("last_workflow_error", None)
                resp_data = trigger_research(prompt, user_id)
                st.session_state["is_researching"] = True
                st.session_state["active_task_id"] = resp_data.get("task_id")
                st.toast("🚀 Swarm activated! Gathering and synthesizing sources...")
                st.rerun()
            except Exception as e:
                st.session_state["last_query"] = None
                st.error(f"Research request rejected: {e}")

    # ── LIVE SWARM STEPPER (When active) ────────────────────────────────
    if st.session_state.get("is_researching"):
        wf = get_workflow_progress(user_id, st.session_state.get("active_task_id"))
        wf_stage = wf["stage"] if wf else "search"
        wf_status = wf["status"] if wf else "in_progress"
        stepper = compute_stepper_state(wf_stage, wf_status)

        if stepper["is_terminal"]:
            st.session_state["is_researching"] = False
            st.session_state["active_task_id"] = None
            if wf_status in ("failed", "timed_out"):
                err_msg = f"Research {wf_status.replace('_', ' ')}: {wf.get('error') or 'Unknown error'}"
                st.session_state["last_workflow_error"] = err_msg
                st.error(err_msg)
            elif wf_status == "cancelled":
                st.warning("Research workflow cancelled.")
            else:
                st.toast("🎉 Research complete!")
        else:
            created_at = wf.get("created_at") if wf else None
            if created_at is not None:
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=UTC)
                elapsed = max(0, int((datetime.now(UTC) - created_at).total_seconds()))
            else:
                poll_count = st.session_state.get("poll_count", 0)
                elapsed = poll_count * 2
                st.session_state["poll_count"] = poll_count + 1

            step_classes = stepper["step_classes"]
            stage_name = stepper["stage_label"]

            st.markdown(
                f"""
                <div class="stepper-box">
                  <div class="stepper-header">
                    <div>
                      <span class="stepper-title">🔄 Active Research Swarm: {stage_name}</span>
                    </div>
                    <div>
                      <span style="font-size: 12px; color: #94a3b8; background: rgba(255,255,255,0.1);
                                   padding: 4px 10px; border-radius: 6px;">
                        ⏱ Elapsed: {elapsed}s
                      </span>
                    </div>
                  </div>
                  <div class="stepper-steps">
                    <div class="step-pill {step_classes[0]}">1. Search</div>
                    <div class="step-pill {step_classes[1]}">2. Extraction</div>
                    <div class="step-pill {step_classes[2]}">3. Synthesis</div>
                    <div class="step-pill {step_classes[3]}">4. Grounding</div>
                    <div class="step-pill {step_classes[4]}">5. Save</div>
                  </div>
                </div>
                """,
                unsafe_allow_html=True
            )

            col_spin, col_stop = st.columns([0.85, 0.15])
            with col_stop:
                if st.button("🛑 Stop Search", key="stop_search_btn", use_container_width=True):
                    cancel_workflow(user_id, st.session_state.get("active_task_id"))
                    st.session_state["is_researching"] = False
                    st.session_state["active_task_id"] = None
                    st.toast("🛑 Research workflow cancelled.")
                    st.rerun()

            time.sleep(2)
            st.rerun()

    # ── CHAT & REPORT STREAM ───────────────────────────────────────────
    for idx, item in enumerate(st.session_state["chat_history"]):
        if item["type"] == "user":
            with st.chat_message("user"):
                st.markdown(item["content"])

        elif item["type"] == "assistant":
            with st.chat_message("assistant"):
                st.markdown(item["content"])

        elif item["type"] == "report":
            path = Path(item["path"])
            if path.exists():
                try:
                    content = read_report(path, user_id=user_id)
                except PermissionError:
                    with st.chat_message("assistant"):
                        st.error("Access denied to report.")
                    continue
                papers = extract_paper_links(content)
                summary_md = extract_summary_from_report(content)

                meta_path = path.with_suffix(".meta.json")
                html_path = path.with_suffix(".html")

                checksum = None
                word_count = len(content.split())
                sources_count = len(papers)
                meta_data = {}

                if meta_path.exists():
                    try:
                        meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
                        checksum = meta_data.get("checksum")
                        word_count = meta_data.get("word_count", word_count)
                        sources_count = meta_data.get("sources_count", sources_count)
                    except Exception:
                        pass

                with st.chat_message("assistant"):
                    with st.container(border=True):
                        # Header with badges
                        checksum_badge_html = format_checksum_badge(checksum)
                        safe_name = html.escape(path.name, quote=True)
                        st.markdown(
                            f"""
                            <div style="display: flex; justify-content: space-between;
                                        align-items: center; margin-bottom: 12px;">
                              <div>
                                <span style="font-weight: 700; font-size: 16px; color: #0f172a;">
                                  📄 {safe_name}
                                </span>
                              </div>
                              <div>
                                <span class="meta-tag">📝 {word_count} words</span>
                                <span class="meta-tag">📚 {sources_count} sources</span>
                                {checksum_badge_html}
                              </div>
                            </div>
                            """,
                            unsafe_allow_html=True
                        )

                        # Tabbed Report View
                        tab_report, tab_sources = st.tabs([
                            "📖 Synthesis Report",
                            f"📚 Sources & Citations ({len(papers)})"
                        ])

                        with tab_report:
                            if summary_md:
                                st.markdown(summary_md)

                        with tab_sources:
                            if not papers:
                                st.info("No external URLs or citations detected in this report.")
                            else:
                                st.markdown(f"**Verified Academic Sources ({len(papers)} papers):**")
                                for p_idx, paper in enumerate(papers):
                                    is_pdf = str(paper.get("is_pdf")).lower() == "true"
                                    pdf_badge = "📄 **PDF Available**" if is_pdf else "🔗 **Web Link**"
                                    with st.container(border=True):
                                        st.markdown(f"**{p_idx+1}. [{paper['title']}]({paper['url']})**")
                                        st.caption(f"Target: `{paper['url']}` | Status: {pdf_badge}")

                        # Multi-Format Export Toolbar
                        st.markdown("---")
                        st.markdown("###### 📥 Export Research Report:")
                        dl_cols = st.columns(4)
                        with dl_cols[0]:
                            st.download_button(
                                label="📥 Markdown (.md)",
                                data=content,
                                file_name=path.name,
                                mime="text/markdown",
                                key=f"dl_md_{idx}",
                                use_container_width=True
                            )
                        with dl_cols[1]:
                            # Generate PDF bytes via reportlab
                            try:
                                pdf_bytes = build_summary_pdf_bytes(content, f"SentinelARC: {path.stem}")
                                st.download_button(
                                    label="📄 PDF Document (.pdf)",
                                    data=pdf_bytes,
                                    file_name=path.with_suffix(".pdf").name,
                                    mime="application/pdf",
                                    key=f"dl_pdf_{idx}",
                                    use_container_width=True
                                )
                            except Exception as pdf_err:
                                st.caption(f"PDF unavailable: {pdf_err}")
                        with dl_cols[2]:
                            if html_path.exists():
                                st.download_button(
                                    label="🌐 Standalone HTML (.html)",
                                    data=html_path.read_text(encoding="utf-8"),
                                    file_name=html_path.name,
                                    mime="text/html",
                                    key=f"dl_html_{idx}",
                                    use_container_width=True
                                )
                        with dl_cols[3]:
                            if meta_path.exists():
                                st.download_button(
                                    label="📊 Metadata JSON (.json)",
                                    data=meta_path.read_text(encoding="utf-8"),
                                    file_name=meta_path.name,
                                    mime="application/json",
                                    key=f"dl_meta_{idx}",
                                    use_container_width=True
                                )

            else:
                with st.chat_message("assistant"):
                    st.warning(f"Report file `{path.name}` not found or still generating...")


if __name__ == "__main__":
    main()
