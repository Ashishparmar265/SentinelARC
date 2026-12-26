import base64
import html
import json
import os
import re
import time
import uuid
from datetime import UTC, datetime
from functools import lru_cache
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
LOGO_PATH = Path(__file__).resolve().parent / "assets" / "sentinelarc_logo.png"
FAVICON_PATH = Path(__file__).resolve().parent / "assets" / "sentinelarc_favicon.png"


@lru_cache(maxsize=1)
def get_logo_data_uri() -> str:
    """Load the SentinelARC brand emblem PNG as a cached base64 data URI."""
    try:
        if LOGO_PATH.exists():
            raw = LOGO_PATH.read_bytes()
            return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    except OSError:
        pass
    return ""


def render_logo_img(size: int = 28) -> str:
    """Render an inline SentinelARC logo <img> tag with fallback if asset is missing."""
    uri = get_logo_data_uri()
    if not uri:
        return "<span>⚡</span>"
    return (
        f'<img src="{uri}" width="{int(size)}" height="{int(size)}" alt="SentinelARC logo" '
        f'style="width:{int(size)}px;height:{int(size)}px;object-fit:contain;'
        'vertical-align:middle;flex-shrink:0;" />'
    )


def render_brand_wordmark() -> str:
    """Render the two-tone SentinelARC brand wordmark matching the brand identity."""
    return 'Sentinel<span style="color:#2563eb;">ARC</span>'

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


def _login_bg_mesh_url() -> str:
    """Return subtle inline SVG constellation mesh data URI for login background."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="420" viewBox="0 0 420 420">'
        '<g stroke="#cbd5e1" stroke-width="1" opacity="0.55" fill="none">'
        '<path d="M40,60 L140,95 L220,35 L330,110 L380,45"/>'
        '<path d="M140,95 L180,200 L290,220 L330,110"/>'
        '<path d="M40,60 L90,185 L180,200 L110,310 L230,340 L290,220"/>'
        '<path d="M180,200 L230,340 L360,310 L290,220"/>'
        '<path d="M25,260 L90,185 L220,35"/>'
        "</g>"
        '<g fill="#94a3b8" opacity="0.55">'
        '<circle cx="40" cy="60" r="3"/><circle cx="140" cy="95" r="3.5"/>'
        '<circle cx="220" cy="35" r="3"/><circle cx="330" cy="110" r="3.5"/>'
        '<circle cx="380" cy="45" r="2.5"/><circle cx="180" cy="200" r="4"/>'
        '<circle cx="290" cy="220" r="3.5"/><circle cx="90" cy="185" r="3"/>'
        '<circle cx="110" cy="310" r="2.5"/><circle cx="230" cy="340" r="3.5"/>'
        '<circle cx="360" cy="310" r="3"/><circle cx="25" cy="260" r="2.5"/>'
        "</g></svg>"
    )
    return f'url("data:image/svg+xml,{quote(svg)}")'


def show_login_page():
    mesh_bg = _login_bg_mesh_url()
    sys_status = get_system_status_summary()
    left_badge, right_badge = build_login_status_badges(sys_status)

    st.markdown(
        f"""
        <style>
          @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
          html, body, [class*="css"], .stApp {{
            font-family: 'Inter', sans-serif !important;
            background-color: #f8fafc !important;
            color: #0f172a;
          }}
          .stApp {{
            background-image: {mesh_bg}, {mesh_bg};
            background-position: top -20px right -20px, bottom -20px left -20px;
            background-repeat: no-repeat, no-repeat;
            background-size: 420px 420px, 420px 420px;
          }}
          section[data-testid="stSidebar"],
          [data-testid="collapsedControl"],
          #MainMenu,
          footer,
          [data-testid="stToolbar"],
          [data-testid="stDecoration"] {{
            display: none !important;
          }}
          header[data-testid="stHeader"] {{
            background: transparent !important;
          }}
          [data-testid="stMainBlockContainer"] {{
            max-width: 500px !important;
            margin: 20px auto 32px auto !important;
            padding: 0 14px !important;
          }}
          div[data-testid="stVerticalBlockBorderWrapper"] {{
            background: #ffffff !important;
            border: 1px solid #e2e8f0 !important;
            border-radius: 18px !important;
            padding: 28px 30px 22px 30px !important;
            box-shadow: 0 14px 40px -12px rgba(15, 23, 42, 0.08) !important;
          }}
          [data-testid="stForm"] {{
            border: none !important;
            padding: 0 !important;
            background: transparent !important;
          }}
          .login-brand-wrap {{
            text-align: center;
            margin-bottom: 12px;
          }}
          .login-brand-row {{
            display: inline-flex;
            align-items: center;
            gap: 8px;
            font-size: 27px;
            font-weight: 700;
            color: #0f172a;
            letter-spacing: -0.025em;
            line-height: 1.15;
          }}
          .login-brand-sub {{
            font-size: 13px;
            color: #64748b;
            margin-top: 5px;
          }}
          .login-status-row {{
            display: flex;
            align-items: center;
            justify-content: center;
            flex-wrap: wrap;
            gap: 12px;
            margin: 10px 0 16px 0;
          }}
          .ls-pill {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            font-size: 12px;
            font-weight: 600;
            padding: 4px 12px;
            border-radius: 9999px;
          }}
          .ls-pill-green {{
            background: #16a34a;
            color: #ffffff;
          }}
          .ls-pill-amber {{
            background: #fef3c7;
            color: #92400e;
            border: 1px solid #fde68a;
          }}
          .ls-pill-offline {{
            background: #f1f5f9;
            color: #475569;
            border: 1px solid #cbd5e1;
          }}
          .ls-broker {{
            display: inline-flex;
            align-items: center;
            gap: 5px;
            font-size: 12.5px;
            font-weight: 500;
            color: #334155;
          }}
          .ls-broker-amber {{ color: #b45309; }}
          .ls-broker-offline {{ color: #64748b; }}

          /* Pill Mode Toggle */
          [data-testid="stSegmentedControl"] {{
            display: flex !important;
            justify-content: center !important;
            margin: 2px 0 10px 0 !important;
          }}
          [data-testid="stSegmentedControl"] > div {{
            background: #f1f5f9 !important;
            border: 1px solid #e2e8f0 !important;
            border-radius: 9999px !important;
            padding: 3px !important;
            width: fit-content !important;
          }}
          [data-testid="stSegmentedControl"] button {{
            border-radius: 9999px !important;
            font-size: 13px !important;
            font-weight: 500 !important;
            padding: 5px 20px !important;
            color: #475569 !important;
          }}
          [data-testid="stSegmentedControl"] button[aria-checked="true"],
          [data-testid="stSegmentedControl"] button[aria-pressed="true"] {{
            background: #2563eb !important;
            color: #ffffff !important;
            font-weight: 600 !important;
            box-shadow: 0 2px 6px rgba(37, 99, 235, 0.25) !important;
          }}

          .login-heading {{
            text-align: center;
            margin: 6px 0 16px 0;
          }}
          .login-heading h2 {{
            font-size: 22px;
            font-weight: 700;
            color: #0f172a;
            margin: 0 0 4px 0;
            letter-spacing: -0.02em;
          }}
          .login-heading p {{
            font-size: 13px;
            color: #64748b;
            margin: 0;
          }}
          [data-baseweb="input"] {{
            border-radius: 10px !important;
            border-color: #cbd5e1 !important;
            background-color: #ffffff !important;
          }}
          [data-baseweb="input"]:focus-within {{
            border-color: #2563eb !important;
            box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.14) !important;
          }}
          div.stButton > button[kind="primary"],
          div[data-testid="stFormSubmitButton"] > button[kind="primary"] {{
            background-color: #2563eb !important;
            border-color: #2563eb !important;
            color: #ffffff !important;
            border-radius: 10px !important;
            font-weight: 600 !important;
            font-size: 14px !important;
            min-height: 44px !important;
          }}
          div.stButton > button[kind="primary"]:hover,
          div[data-testid="stFormSubmitButton"] > button[kind="primary"]:hover {{
            background-color: #1d4ed8 !important;
            border-color: #1d4ed8 !important;
          }}
          .login-forgot-details {{
            text-align: right;
            padding-top: 8px;
          }}
          .login-forgot-details summary {{
            list-style: none;
            cursor: pointer;
            font-size: 12.5px;
            font-weight: 500;
            color: #2563eb;
          }}
          .login-forgot-details summary::-webkit-details-marker {{
            display: none;
          }}
          .login-forgot-note {{
            margin-top: 6px;
            text-align: left;
            font-size: 11.5px;
            line-height: 1.45;
            color: #475569;
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 8px 10px;
          }}
          .login-security-note {{
            display: flex;
            align-items: flex-start;
            gap: 9px;
            background: #fffbeb;
            border: 1px solid #fde68a;
            border-radius: 10px;
            padding: 10px 13px;
            margin-top: 10px;
            font-size: 12px;
            line-height: 1.45;
            color: #92400e;
          }}
          .login-footer-line {{
            text-align: center;
            font-size: 11px;
            color: #64748b;
            margin-top: 16px;
            padding-top: 4px;
          }}
        </style>
        """,
        unsafe_allow_html=True,
    )

    left_cls = f"ls-pill ls-pill-{html.escape(left_badge['tone'], quote=True)}"
    right_cls = (
        "ls-broker"
        if right_badge["tone"] == "active"
        else f"ls-broker ls-broker-{html.escape(right_badge['tone'], quote=True)}"
    )

    with st.container(border=True):
        st.markdown(
            f"""
            <div class="login-brand-wrap">
              <div style="margin-bottom: 6px;">{render_logo_img(58)}</div>
              <div class="login-brand-row">{render_brand_wordmark()}</div>
              <div class="login-brand-sub">
                Asynchronous Distributed Multi-Agent Academic Framework
              </div>
            </div>
            <div class="login-status-row">
              <span class="{left_cls}">
                <span>●</span>
                <span>{html.escape(left_badge['label'], quote=True)}</span>
              </span>
              <span class="{right_cls}">
                <span>{html.escape(right_badge['icon'], quote=True)}</span>
                <span>{html.escape(right_badge['label'], quote=True)}</span>
              </span>
            </div>
            """,
            unsafe_allow_html=True,
        )

        st.session_state.setdefault("auth_view", "Sign In")
        selected_view = st.segmented_control(
            "Account Mode",
            ["Sign In", "Create Account"],
            default=st.session_state["auth_view"],
            label_visibility="collapsed",
            key="login_view_toggle",
        )
        if selected_view and selected_view != st.session_state["auth_view"]:
            st.session_state["auth_view"] = selected_view
            st.rerun()

        active_view = st.session_state["auth_view"]
        if active_view == "Sign In":
            st.markdown(
                """
                <div class="login-heading">
                  <h2>Welcome Back</h2>
                  <p>Sign in to access your literature discovery workbench</p>
                </div>
                """,
                unsafe_allow_html=True,
            )

            with st.form("login_form", border=False):
                username = st.text_input(
                    "Username",
                    placeholder="e.g. ashish",
                    icon=":material/person:",
                    autocomplete="username",
                ).strip()
                password = st.text_input(
                    "Password",
                    type="password",
                    placeholder="••••••••",
                    icon=":material/lock:",
                    autocomplete="current-password",
                )
                opt_c1, opt_c2 = st.columns([0.65, 0.35])
                with opt_c1:
                    remember_me = st.checkbox("Keep me signed in on this device", value=True)
                with opt_c2:
                    st.markdown(
                        """
                        <details class="login-forgot-details">
                          <summary>Forgot password?</summary>
                          <div class="login-forgot-note">
                            Accounts auto-unlock 15 minutes after failed-attempt lockout.
                            For forgotten credentials, ask your local workspace admin.
                          </div>
                        </details>
                        """,
                        unsafe_allow_html=True,
                    )

                submit = st.form_submit_button(
                    "Sign In to Workspace  →",
                    use_container_width=True,
                    type="primary",
                )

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
                            st.session_state["_pending_cookie_html"] = build_set_session_cookie_html(
                                token, max_age
                            )

                            st.toast("👋 Welcome back to SentinelARC!")
                            st.rerun()
                        else:
                            st.error(auth_error or "Invalid username or password.")

            st.markdown(
                """
                <div class="login-security-note">
                  <span>🔒</span>
                  <div>
                    <strong>Security Note:</strong> Per-username lockout protection active
                    (Max 5 attempts before 15-min cooldown)
                  </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

        else:
            st.markdown(
                """
                <div class="login-heading">
                  <h2>Create Account</h2>
                  <p>Provision an isolated literature discovery workspace</p>
                </div>
                """,
                unsafe_allow_html=True,
            )

            with st.form("register_form", border=False):
                reg_username = st.text_input(
                    "Username",
                    placeholder="e.g. ashish (3-30 chars)",
                    icon=":material/person:",
                    autocomplete="username",
                ).strip()
                reg_password = st.text_input(
                    "Password",
                    type="password",
                    placeholder="Minimum 8 characters",
                    icon=":material/lock:",
                    autocomplete="new-password",
                )
                reg_submit = st.form_submit_button(
                    "Create Account  →",
                    use_container_width=True,
                    type="primary",
                )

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

            st.markdown(
                """
                <div class="login-security-note">
                  <span>🛡️</span>
                  <div>
                    <strong>Account Policy:</strong> Passwords require at least 8 characters
                    (Passlib Bcrypt); max 3 registrations/hour per IP.
                  </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

        st.markdown(
            """
            <div class="login-footer-line">
              SentinelARC • Secured by FastAPI, Passlib (Bcrypt) &amp; SQLite • Multi-Tenant Protected
            </div>
            """,
            unsafe_allow_html=True,
        )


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


def extract_grounding_callout(markdown_content: str) -> tuple[dict[str, Any] | None, str]:
    """
    Extract a leading GFM `> [!NOTE]` Report Grounding Check callout from report markdown so
    Streamlit can render it as a clean styled banner without a literal `[!NOTE]` string.
    Returns `(callout_data, remaining_markdown)` or `(None, markdown_content)` if absent.
    """
    if not markdown_content:
        return None, ""

    pattern = re.compile(
        r"(?ms)^(#\s+[^\n]+\n+)?\s*>\s*\[!NOTE\]\s*\n((?:>[^\n]*\n?)+)"
    )
    match = pattern.match(markdown_content)
    if not match:
        return None, markdown_content

    block = match.group(2)
    if "Report Grounding Check" not in block and "Scholarly Verification" not in block:
        return None, markdown_content

    cleaned_lines = [re.sub(r"^\s*>\s?", "", ln).rstrip() for ln in block.splitlines()]
    heading = "Report Grounding Check"
    items: list[str] = []
    sub_items: list[str] = []

    for ln in cleaned_lines:
        stripped = ln.strip()
        if not stripped:
            continue
        if stripped.startswith("###"):
            heading = re.sub(r"^#+\s*", "", stripped).replace("🛡️", "").strip() or heading
        elif stripped.startswith("- "):
            items.append(stripped[2:].strip())
        elif stripped.startswith("* "):
            sub_items.append(stripped[2:].strip())

    upper_block = block.upper()
    if "NOT GROUNDED" in upper_block or "CONTRADICTIONS DETECTED" in upper_block:
        tone = "danger"
    elif "PARTIALLY GROUNDED" in upper_block or "CONSENSUS" in upper_block or "GROUNDED" in upper_block:
        tone = "success" if "GROUNDED" in upper_block and "PARTIALLY" not in upper_block else "warning"
    else:
        tone = "neutral"

    title_prefix = (match.group(1) or "").strip()
    remainder = markdown_content[match.end():].lstrip("\n")

    return {
        "title": title_prefix,
        "heading": heading,
        "items": items,
        "sub_items": sub_items,
        "tone": tone,
    }, remainder


def _format_inline_callout_markdown(raw_text: str) -> str:
    """Safely escape text and render basic **bold** and *italic* markers for HTML callout cards."""
    escaped = html.escape(raw_text, quote=True)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def render_grounding_callout_html(callout: dict[str, Any]) -> str:
    """Build clean HTML for a parsed Report Grounding Check callout card."""
    tone = callout.get("tone", "neutral")
    palette = {
        "danger": ("#fef2f2", "#fecaca", "#b91c1c"),
        "success": ("#ecfdf5", "#a7f3d0", "#047857"),
        "warning": ("#fffbeb", "#fde68a", "#b45309"),
        "neutral": ("#f8fafc", "#e2e8f0", "#334155"),
    }
    bg, border, title_color = palette.get(tone, palette["neutral"])

    items_html = "".join(
        f"<li>{_format_inline_callout_markdown(item)}</li>" for item in callout.get("items", [])
    )
    sub_html = "".join(
        f"<li class='gc-sub'>{_format_inline_callout_markdown(sub)}</li>"
        for sub in callout.get("sub_items", [])
    )
    heading = html.escape(callout.get("heading", "Report Grounding Check"), quote=True)

    return (
        f'<div class="grounding-callout" style="background:{bg}; border:1px solid {border};">'
        f'  <div class="grounding-callout-title" style="color:{title_color};">'
        f'    <span>🛡️</span><span>{heading}</span>'
        f"  </div>"
        f'  <ul class="grounding-callout-list">{items_html}{sub_html}</ul>'
        f"</div>"
    )


def _read_report_meta_summary(fpath: str) -> dict[str, Any]:
    """Read lightweight metadata (sources_count, word_count, checksum) from sidecar if present."""
    try:
        meta_path = Path(fpath).with_suffix(".meta.json")
        if meta_path.exists():
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def get_system_status_summary(api_url: str | None = None) -> dict[str, dict[str, str]]:
    """Probe FastAPI /health and SQLite DB to show honest live system status in the sidebar."""
    target_api = (api_url or API_URL).rstrip("/")
    gateway_label = "Offline"
    gateway_dot = "red"
    swarm_label = "Unavailable"
    swarm_dot = "red"
    agents_active: int | None = None
    mode = "distributed-workers"
    bus_ok = False
    orchestrator_ready = False

    try:
        resp = requests.get(f"{target_api}/health", timeout=0.8)
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if isinstance(data, dict):
            raw_agents = data.get("agents_active")
            if isinstance(raw_agents, int):
                agents_active = raw_agents
            if isinstance(data.get("mode"), str):
                mode = data["mode"]
            bus_ok = bool(data.get("bus_connected", False))
            orchestrator_ready = bool(data.get("orchestrator_ready", False))

        if resp.status_code == 200:
            gateway_label = "Online"
            gateway_dot = "green"
            if bus_ok:
                swarm_label = "In-Process" if mode == "in-process" else "Connected (RMQ)"
                swarm_dot = "green"
            else:
                swarm_label = "Connecting"
                swarm_dot = "amber"
        else:
            gateway_label = "Initializing"
            gateway_dot = "amber"
            swarm_label = "Reconnecting"
            swarm_dot = "amber"
    except Exception:
        pass

    cache_label = "Active (WAL)"
    cache_dot = "green"
    try:
        from sqlalchemy import text

        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
        finally:
            db.close()
    except Exception:
        cache_label = "Error"
        cache_dot = "red"

    return {
        "swarm": {"label": swarm_label, "dot": swarm_dot},
        "cache": {"label": cache_label, "dot": cache_dot},
        "gateway": {"label": gateway_label, "dot": gateway_dot},
        "details": {
            "agents_active": agents_active,
            "mode": mode,
            "bus_connected": bus_ok,
            "orchestrator_ready": orchestrator_ready,
        },
    }


def build_login_status_badges(sys_status: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Build honest worker-count and broker status badges for the login screen."""
    gw = sys_status.get("gateway", {})
    swarm = sys_status.get("swarm", {})
    details = sys_status.get("details", {})

    agents_active = details.get("agents_active")
    mode = details.get("mode", "distributed-workers")
    orchestrator_ready = bool(details.get("orchestrator_ready", False))

    if gw.get("dot") == "green":
        if isinstance(agents_active, int) and agents_active > 0:
            worker_label = (
                f"{agents_active}/7 Agent Workers Online"
                if agents_active <= 7
                else f"{agents_active} Agent Workers Online"
            )
            left_badge = {"label": worker_label, "tone": "green"}
        elif orchestrator_ready:
            left_badge = {"label": "Swarm Gateway Online", "tone": "green"}
        else:
            left_badge = {"label": "Gateway Online", "tone": "amber"}
    elif gw.get("dot") == "amber":
        left_badge = {"label": "Gateway Initializing", "tone": "amber"}
    else:
        left_badge = {"label": "API Gateway Offline", "tone": "offline"}

    if swarm.get("dot") == "green":
        if mode == "in-process":
            right_badge = {"label": "In-Process Swarm", "icon": "⚡", "tone": "active"}
        else:
            right_badge = {"label": "RabbitMQ Active", "icon": "🐰", "tone": "active"}
    elif swarm.get("dot") == "amber":
        right_badge = {"label": "RabbitMQ Connecting", "icon": "⏳", "tone": "amber"}
    else:
        right_badge = {"label": "Broker Offline", "icon": "🔌", "tone": "offline"}

    return left_badge, right_badge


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


@st.fragment(run_every=2)
def _render_live_stepper_fragment(user_id: int) -> None:
    """Non-blocking 2s polling fragment for active research swarm progress."""
    if not st.session_state.get("is_researching"):
        return

    task_id = st.session_state.get("active_task_id")
    wf = get_workflow_progress(user_id, task_id)
    wf_stage = wf["stage"] if wf else "search"
    wf_status = wf["status"] if wf else "in_progress"
    stepper = compute_stepper_state(wf_stage, wf_status)

    if stepper["is_terminal"]:
        st.session_state["is_researching"] = False
        st.session_state["active_task_id"] = None
        if wf_status in ("failed", "timed_out"):
            st.session_state["last_workflow_error"] = (
                f"Research {wf_status.replace('_', ' ')}: {wf.get('error') or 'Unknown error'}"
            )
        elif wf_status == "cancelled":
            st.session_state["_pending_toast"] = ("warning", "Research workflow cancelled.")
        else:
            st.session_state["_pending_toast"] = (
                "toast",
                "🎉 Research complete! Synthesized report loaded below.",
            )
        st.rerun()
        return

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
    stage_name = html.escape(stepper["stage_label"], quote=True)

    st.markdown(
        f"""
        <div class="stepper-box">
          <div class="stepper-header">
            <div>
              <span class="stepper-title">🔄 Active Research Swarm: {stage_name}</span>
            </div>
            <div>
              <span class="stepper-elapsed">⏱ Elapsed: {elapsed}s</span>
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
        unsafe_allow_html=True,
    )

    _, col_stop = st.columns([0.82, 0.18])
    with col_stop:
        if st.button("🛑 Stop Search", key="stop_search_btn", use_container_width=True):
            cancel_workflow(user_id, task_id)
            st.session_state["is_researching"] = False
            st.session_state["active_task_id"] = None
            st.toast("🛑 Research workflow cancelled.")
            st.rerun()


def main():
    page_icon_val = str(FAVICON_PATH) if FAVICON_PATH.exists() else "⚡"
    st.set_page_config(
        page_title="SentinelARC — Academic Swarm Dashboard",
        page_icon=page_icon_val,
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
          html, body, [class*="css"], .stApp {
            font-family: 'Inter', sans-serif !important;
            background-color: #f8fafc;
            color: #0f172a;
          }
          code, pre {
            font-family: 'JetBrains Mono', monospace !important;
          }

          /* Hide Streamlit chrome cleanly while keeping sidebar collapse accessible */
          #MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"],
          [data-testid="stStatusWidget"] {
            visibility: hidden;
          }
          header[data-testid="stHeader"] {
            background: transparent !important;
            height: 2.2rem !important;
          }
          [data-testid="stMainBlockContainer"] {
            max-width: 1020px;
            padding-top: 0.75rem !important;
            padding-bottom: 6.5rem !important;
          }

          /* Sidebar Styling */
          section[data-testid="stSidebar"] {
            background-color: #ffffff !important;
            border-right: 1px solid #e2e8f0;
            box-shadow: 2px 0 12px rgba(15, 23, 42, 0.02);
            min-width: 276px !important;
            max-width: 296px !important;
          }
          section[data-testid="stSidebar"] > div:first-child {
            padding-top: 1.15rem !important;
          }

          /* Sidebar Brand Header */
          .sb-brand {
            display: flex;
            align-items: center;
            gap: 10px;
            padding: 2px 2px 14px 2px;
          }
          .sb-brand-icon {
            font-size: 22px;
            line-height: 1;
          }
          .sb-brand-title {
            font-size: 17px;
            font-weight: 700;
            color: #0f172a;
            letter-spacing: -0.02em;
            line-height: 1.2;
          }
          .sb-brand-sub {
            font-size: 11.5px;
            color: #64748b;
            margin-top: 1px;
          }

          /* Primary CTA Button (+ New Research Session) */
          section[data-testid="stSidebar"] button[kind="primary"] {
            background-color: #2563eb !important;
            border: 1px solid #2563eb !important;
            color: #ffffff !important;
            border-radius: 10px !important;
            font-weight: 600 !important;
            font-size: 13.5px !important;
            padding: 0.52rem 0.9rem !important;
            box-shadow: 0 2px 6px rgba(37, 99, 235, 0.22);
          }
          section[data-testid="stSidebar"] button[kind="primary"]:hover {
            background-color: #1d4ed8 !important;
            border-color: #1d4ed8 !important;
          }

          /* Sidebar Segmented Mode Toggle */
          section[data-testid="stSidebar"] [data-testid="stSegmentedControl"] {
            width: 100%;
            margin-top: 4px;
            margin-bottom: 10px;
          }
          section[data-testid="stSidebar"] [data-testid="stSegmentedControl"] > div {
            background: #f1f5f9 !important;
            border: 1px solid #e2e8f0 !important;
            border-radius: 10px !important;
            padding: 3px !important;
            width: 100%;
          }
          section[data-testid="stSidebar"] [data-testid="stSegmentedControl"] button {
            flex: 1 1 0;
            font-size: 12px !important;
            font-weight: 500 !important;
            border-radius: 8px !important;
          }
          section[data-testid="stSidebar"] [data-testid="stSegmentedControl"] button[aria-checked="true"],
          section[data-testid="stSidebar"] [data-testid="stSegmentedControl"] button[aria-pressed="true"] {
            background: #ffffff !important;
            color: #0f172a !important;
            font-weight: 600 !important;
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.08);
          }

          /* Section Heading in Sidebar */
          .sb-section-label {
            font-size: 10.5px;
            font-weight: 700;
            letter-spacing: 0.07em;
            color: #64748b;
            text-transform: uppercase;
            margin: 12px 2px 8px 2px;
          }

          /* Sidebar History Item Rows */
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"] {
            gap: 0.25rem !important;
            align-items: center !important;
            margin-bottom: 4px !important;
          }
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]
          [data-testid="stColumn"]:first-child button[kind="secondary"] {
            background: transparent !important;
            border: 1px solid transparent !important;
            border-radius: 10px !important;
            text-align: left !important;
            justify-content: flex-start !important;
            padding: 7px 10px !important;
            min-height: 0 !important;
            color: #1e293b !important;
          }
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]
          [data-testid="stColumn"]:first-child button[kind="secondary"]:hover {
            background: #f8fafc !important;
            border-color: #e2e8f0 !important;
          }
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]
          [data-testid="stColumn"]:first-child button[kind="secondary"] p {
            font-size: 12.5px !important;
            line-height: 1.35 !important;
            text-align: left !important;
            margin: 0 !important;
          }
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]:has(.sa-active-marker)
          [data-testid="stColumn"]:first-child button[kind="secondary"] {
            background: #eef2ff !important;
            border-color: #c7d2fe !important;
            color: #0f172a !important;
          }
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]
          [data-testid="stColumn"]:last-child button[kind="secondary"] {
            background: transparent !important;
            border: 1px solid transparent !important;
            border-radius: 8px !important;
            padding: 4px !important;
            min-height: 0 !important;
            opacity: 0.45;
          }
          section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]
          [data-testid="stColumn"]:last-child button[kind="secondary"]:hover {
            opacity: 1;
            background: #fee2e2 !important;
            border-color: #fecaca !important;
          }

          /* System Status Card at bottom of sidebar */
          .sb-status-card {
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 12px;
            padding: 12px 14px;
            margin-top: 20px;
          }
          .sb-status-header {
            font-size: 10.5px;
            font-weight: 700;
            letter-spacing: 0.06em;
            color: #64748b;
            text-transform: uppercase;
            margin-bottom: 8px;
          }
          .sb-status-row {
            display: flex;
            align-items: center;
            gap: 8px;
            font-size: 12px;
            color: #334155;
            padding: 3px 0;
          }
          .sb-dot {
            width: 8px;
            height: 8px;
            border-radius: 9999px;
            display: inline-block;
            flex-shrink: 0;
          }
          .sb-dot-green { background: #10b981; }
          .sb-dot-amber { background: #f59e0b; }
          .sb-dot-red { background: #ef4444; }

          /* Top Bar Container */
          .sentinel-top-bar {
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            gap: 10px;
            padding: 10px 16px;
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 12px;
            margin-bottom: 18px;
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03);
          }
          .brand-title {
            font-size: 16px;
            font-weight: 700;
            color: #0f172a;
            letter-spacing: -0.02em;
          }
          .status-badge {
            display: inline-flex;
            align-items: center;
            gap: 5px;
            background: #ecfdf5;
            color: #059669;
            font-size: 11.5px;
            font-weight: 600;
            padding: 2px 10px;
            border-radius: 20px;
            border: 1px solid #a7f3d0;
          }
          .status-badge-amber {
            background: #fffbeb;
            color: #b45309;
            border-color: #fde68a;
          }
          .status-badge-red {
            background: #fef2f2;
            color: #b91c1c;
            border-color: #fecaca;
          }
          .sources-strip {
            font-size: 12px;
            color: #64748b;
          }
          .user-header-wrap {
            display: flex;
            align-items: center;
            justify-content: flex-end;
            gap: 8px;
            padding-top: 8px;
            font-size: 13.5px;
            color: #0f172a;
            font-weight: 600;
          }

          /* Chat Messages & Report Card */
          [data-testid="stChatMessage"] {
            background: transparent !important;
            padding-left: 0 !important;
            padding-right: 0 !important;
          }
          .user-prompt-bubble {
            background: #f1f5f9;
            border: 1px solid #e2e8f0;
            border-radius: 12px;
            padding: 11px 16px;
            font-size: 14px;
            font-weight: 500;
            color: #1e293b;
          }
          div[data-testid="stVerticalBlockBorderWrapper"] {
            background: #ffffff !important;
            border-color: #e2e8f0 !important;
            border-radius: 14px !important;
            box-shadow: 0 2px 8px -2px rgba(15, 23, 42, 0.04);
          }

          /* Report Grounding Callout Card */
          .grounding-callout {
            border-radius: 10px;
            padding: 16px 20px;
            margin: 12px 0 18px 0;
          }
          .grounding-callout-title {
            display: flex;
            align-items: center;
            gap: 8px;
            font-size: 16px;
            font-weight: 700;
            margin-bottom: 10px;
          }
          .grounding-callout-list {
            margin: 0;
            padding-left: 20px;
            font-size: 13.5px;
            line-height: 1.65;
            color: #1e293b;
          }
          .grounding-callout-list li {
            margin-bottom: 3px;
          }
          .grounding-callout-list li.gc-sub {
            margin-left: 16px;
            color: #475569;
          }

          /* Tabs styling */
          button[data-baseweb="tab"] {
            font-size: 13px !important;
            font-weight: 600 !important;
          }
          div[data-baseweb="tab-highlight"] {
            background-color: #2563eb !important;
          }

          /* Swarm Live Stepper */
          .stepper-box {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 14px;
            padding: 18px 22px;
            color: #0f172a;
            margin-bottom: 18px;
            box-shadow: 0 4px 14px -4px rgba(15, 23, 42, 0.06);
          }
          .stepper-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 14px;
          }
          .stepper-title {
            font-size: 14.5px;
            font-weight: 600;
            color: #0f172a;
          }
          .stepper-elapsed {
            font-size: 12px;
            color: #475569;
            background: #f1f5f9;
            border: 1px solid #e2e8f0;
            padding: 4px 10px;
            border-radius: 8px;
            font-weight: 500;
          }
          .stepper-steps {
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            gap: 8px;
          }
          .step-pill {
            padding: 8px 10px;
            border-radius: 8px;
            font-size: 11.5px;
            font-weight: 600;
            text-align: center;
          }
          .step-done {
            background: #ecfdf5;
            color: #059669;
            border: 1px solid #a7f3d0;
          }
          .step-active {
            background: #eff6ff;
            color: #2563eb;
            border: 1px solid #93c5fd;
            animation: pulse-ring 1.5s infinite;
          }
          .step-pending {
            background: #f8fafc;
            color: #94a3b8;
            border: 1px solid #e2e8f0;
          }
          @keyframes pulse-ring {
            0% { box-shadow: 0 0 0 0 rgba(37, 99, 235, 0.35); }
            70% { box-shadow: 0 0 0 6px rgba(37, 99, 235, 0); }
            100% { box-shadow: 0 0 0 0 rgba(37, 99, 235, 0); }
          }

          /* Metadata Badge Tags */
          .meta-tag {
            display: inline-block;
            padding: 3px 9px;
            background: #f8fafc;
            border-radius: 6px;
            font-size: 11.5px;
            color: #475569;
            margin-left: 6px;
            border: 1px solid #e2e8f0;
            font-weight: 500;
          }
          .checksum-badge {
            background: #eff6ff;
            color: #2563eb;
            border: 1px solid #bfdbfe;
            font-family: 'JetBrains Mono', monospace;
          }

          /* Docked Bottom Chat Input Bar */
          [data-testid="stBottom"] {
            background: linear-gradient(180deg, rgba(248, 250, 252, 0) 0%, #f8fafc 32%) !important;
            padding-top: 16px !important;
            padding-bottom: 10px !important;
          }
          [data-testid="stBottom"] > div {
            max-width: 820px !important;
            margin: 0 auto !important;
          }
          [data-testid="stBottom"] > div::after {
            content:
              "Press Enter to search literature or chat • "
              "Sources: OpenAlex, arXiv, PubMed, Crossref, Semantic Scholar";
            display: block;
            text-align: center;
            font-size: 11px;
            color: #64748b;
            margin-top: 6px;
          }
          [data-testid="stChatInput"] {
            background: #ffffff !important;
            border: 1px solid #cbd5e1 !important;
            border-radius: 16px !important;
            box-shadow: 0 8px 24px -6px rgba(15, 23, 42, 0.1) !important;
            padding: 4px 6px !important;
          }
          [data-testid="stChatInput"]:focus-within {
            border-color: #2563eb !important;
            box-shadow: 0 8px 24px -6px rgba(37, 99, 235, 0.18) !important;
          }
          [data-testid="stChatInputSubmitButton"] {
            background-color: #2563eb !important;
            color: #ffffff !important;
            border-radius: 10px !important;
          }
          [data-testid="stChatInputSubmitButton"]:hover {
            background-color: #1d4ed8 !important;
          }

          /* Empty Welcome Card */
          .welcome-hero {
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 16px;
            padding: 36px 32px;
            text-align: center;
            margin: 28px auto 18px auto;
            max-width: 680px;
            box-shadow: 0 4px 16px -4px rgba(15, 23, 42, 0.04);
          }
          .welcome-hero h2 {
            font-size: 22px;
            font-weight: 700;
            color: #0f172a;
            margin: 8px 0 6px 0;
          }
          .welcome-hero p {
            font-size: 13.5px;
            color: #64748b;
            margin: 0;
          }
        </style>
        """,
        unsafe_allow_html=True,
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
    sys_status = get_system_status_summary()

    # ── TOP BAR (User info & Swarm status) ──────────────────────────────
    swarm_info = sys_status["swarm"]
    gw_info = sys_status["gateway"]
    if gw_info["dot"] == "green" and swarm_info["dot"] == "green":
        badge_cls, badge_text = "status-badge", "● Swarm Active"
    elif gw_info["dot"] == "red":
        badge_cls, badge_text = "status-badge status-badge-red", "● API Offline"
    else:
        badge_cls = "status-badge status-badge-amber"
        badge_text = f"● {html.escape(gw_info['label'], quote=True)}"

    top_col1, top_col2 = st.columns([0.74, 0.26])
    with top_col1:
        st.markdown(
            f"""
            <div class="sentinel-top-bar">
              <span class="brand-title" style="display:inline-flex;align-items:center;gap:7px;">
                {render_logo_img(24)}
                <span>{render_brand_wordmark()}</span>
              </span>
              <span class="{badge_cls}">{badge_text}</span>
              <span class="sources-strip">
                📚 Sources: OpenAlex • arXiv • PubMed • Crossref • Semantic Scholar
              </span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with top_col2:
        user_c1, user_c2 = st.columns([0.52, 0.48])
        with user_c1:
            safe_username = html.escape(str(username), quote=True)
            st.markdown(
                f'<div class="user-header-wrap"><span>👤</span><span>{safe_username}</span></div>',
                unsafe_allow_html=True,
            )
        with user_c2:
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

    # ── SIDEBAR (Navigation, Mode Switch, History & Live System Status) ──
    with st.sidebar:
        st.markdown(
            f"""
            <div class="sb-brand">
              <span class="sb-brand-icon">{render_logo_img(34)}</span>
              <div>
                <div class="sb-brand-title">{render_brand_wordmark()}</div>
                <div class="sb-brand-sub">Multi-Agent Academic Engine</div>
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if st.button("+ New Research Session", use_container_width=True, key="btn_new_chat", type="primary"):
            start_new_chat(st.session_state, all_reports)
            st.rerun()

        if "mode" not in st.session_state:
            saved_mode = st.query_params.get("mode", "research")
            st.session_state["mode"] = "General AI" if saved_mode == "general" else "Research AI"

        mode_options = ["Literature Survey", "General AI Chat"]
        current_label = (
            "General AI Chat" if st.session_state.get("mode") == "General AI" else "Literature Survey"
        )
        selected_mode = st.segmented_control(
            "Intelligence Mode",
            mode_options,
            default=current_label,
            label_visibility="collapsed",
            key="sidebar_mode_toggle",
        )
        if selected_mode:
            new_mode = "General AI" if selected_mode == "General AI Chat" else "Research AI"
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
            cur_model = st.session_state.get("ai_model", allowed_models[0])
            model_idx = allowed_models.index(cur_model) if cur_model in allowed_models else 0
            st.session_state["ai_model"] = st.selectbox(
                "Model Selection",
                allowed_models,
                index=model_idx,
            )

        st.markdown('<div class="sb-section-label">RECENT CHATS &amp; REPORTS</div>', unsafe_allow_html=True)
        if not all_reports:
            st.caption("No reports yet. Submit your first research query!")
        else:
            search_filter = ""
            if len(all_reports) > 6:
                search_filter = st.text_input(
                    "Filter history",
                    placeholder="Filter reports...",
                    label_visibility="collapsed",
                    key="search_filter",
                )
            for rep_id, query, fpath, created_at in reversed(all_reports):
                if search_filter and search_filter.lower() not in query.lower():
                    continue

                is_active = st.session_state.get("active_report_id") == rep_id
                clean_q = " ".join(query.split())
                short_query = clean_q[:30] + ("…" if len(clean_q) > 30 else "")

                meta_summary = _read_report_meta_summary(fpath)
                src_count = meta_summary.get("sources_count")
                date_str = created_at.strftime("%b %d") if created_at else ""
                sub_parts: list[str] = []
                if isinstance(src_count, int):
                    sub_parts.append(f"{src_count} sources")
                if date_str:
                    sub_parts.append(date_str)
                sub_label = " • ".join(sub_parts)
                btn_label = f"📄 {short_query}  \n:gray[{sub_label}]" if sub_label else f"📄 {short_query}"

                col_btn, col_del = st.columns([0.84, 0.16])
                with col_btn:
                    if is_active:
                        st.markdown(
                            '<span class="sa-active-marker" style="display:none"></span>',
                            unsafe_allow_html=True,
                        )
                    if st.button(
                        btn_label,
                        key=f"chat_{rep_id}",
                        use_container_width=True,
                        type="secondary",
                    ):
                        select_report_in_chat(st.session_state, rep_id, query, fpath, all_reports)
                        st.rerun()
                with col_del:
                    if st.button("🗑️", key=f"del_{rep_id}", help="Delete report", use_container_width=True):
                        delete_report(rep_id, fpath, user_id)
                        st.toast("🗑️ Report removed.")
                        st.rerun()

        cache_info = sys_status["cache"]
        st.markdown(
            f"""
            <div class="sb-status-card">
              <div class="sb-status-header">SYSTEM STATUS</div>
              <div class="sb-status-row">
                <span class="sb-dot sb-dot-{html.escape(swarm_info['dot'], quote=True)}"></span>
                <span>RabbitMQ Swarm: {html.escape(swarm_info['label'], quote=True)}</span>
              </div>
              <div class="sb-status-row">
                <span class="sb-dot sb-dot-{html.escape(cache_info['dot'], quote=True)}"></span>
                <span>SQLite Cache: {html.escape(cache_info['label'], quote=True)}</span>
              </div>
              <div class="sb-status-row">
                <span class="sb-dot sb-dot-{html.escape(gw_info['dot'], quote=True)}"></span>
                <span>FastAPI Gateway: {html.escape(gw_info['label'], quote=True)}</span>
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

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

    pending_toast = st.session_state.pop("_pending_toast", None)
    if pending_toast:
        kind, msg = pending_toast
        if kind == "warning":
            st.warning(msg)
        else:
            st.toast(msg)

    if st.session_state.get("last_workflow_error"):
        st.error(st.session_state["last_workflow_error"])

    # ── CHAT & REPORT STREAM ───────────────────────────────────────────
    history_items = st.session_state["chat_history"]
    if not history_items and not st.session_state.get("is_researching"):
        st.markdown(
            f"""
            <div class="welcome-hero">
              <div style="margin-bottom: 8px;">{render_logo_img(52)}</div>
              <h2>{render_brand_wordmark()} Literature &amp; AI Workspace</h2>
              <p>
                Run multi-agent academic synthesis with claim-level NLI grounding checks
                or switch to General AI Chat from the sidebar.
              </p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        starter_queries = [
            "Survey recent RAG hallucination benchmarks",
            "Compare LLM agent security defenses",
            "Transformer KV-cache compression methods",
        ]
        chip_cols = st.columns(len(starter_queries))
        for chip_idx, starter_q in enumerate(starter_queries):
            with chip_cols[chip_idx]:
                if st.button(starter_q, key=f"starter_chip_{chip_idx}", use_container_width=True):
                    st.session_state["pending_query"] = starter_q
                    st.rerun()

    for idx, item in enumerate(history_items):
        if item["type"] == "user":
            # Avoid rendering back-to-back duplicate user bubbles after live workflow completion
            if idx + 1 < len(history_items) and history_items[idx + 1].get("type") == "user":
                cur_txt = str(item.get("content", "")).strip()
                nxt_txt = str(history_items[idx + 1].get("content", "")).strip()
                if cur_txt == nxt_txt or f"Research: {cur_txt}" == nxt_txt:
                    continue
            safe_user_msg = html.escape(str(item["content"]), quote=True)
            with st.chat_message("user"):
                st.markdown(
                    f'<div class="user-prompt-bubble">{safe_user_msg}</div>',
                    unsafe_allow_html=True,
                )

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
                        checksum_badge_html = format_checksum_badge(checksum)
                        safe_name = html.escape(path.name, quote=True)
                        st.markdown(
                            f"""
                            <div style="display: flex; justify-content: space-between;
                                        align-items: center; flex-wrap: wrap; gap: 8px;
                                        margin-bottom: 12px;">
                              <div>
                                <span style="font-weight: 700; font-size: 15px; color: #0f172a;">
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
                            unsafe_allow_html=True,
                        )

                        tab_report, tab_sources = st.tabs([
                            "📖 Synthesis Report",
                            f"📚 Sources & Citations ({len(papers)})",
                        ])

                        with tab_report:
                            callout, body_md = extract_grounding_callout(summary_md)
                            if callout:
                                if callout.get("title"):
                                    st.markdown(callout["title"])
                                st.markdown(render_grounding_callout_html(callout), unsafe_allow_html=True)
                                if body_md:
                                    st.markdown(body_md)
                            elif summary_md:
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
                                        st.markdown(f"**{p_idx + 1}. [{paper['title']}]({paper['url']})**")
                                        st.caption(f"Target: `{paper['url']}` | Status: {pdf_badge}")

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
                                use_container_width=True,
                            )
                        with dl_cols[1]:
                            try:
                                pdf_bytes = build_summary_pdf_bytes(content, f"SentinelARC: {path.stem}")
                                st.download_button(
                                    label="📄 PDF Document (.pdf)",
                                    data=pdf_bytes,
                                    file_name=path.with_suffix(".pdf").name,
                                    mime="application/pdf",
                                    key=f"dl_pdf_{idx}",
                                    use_container_width=True,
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
                                    use_container_width=True,
                                )
                        with dl_cols[3]:
                            if meta_path.exists():
                                st.download_button(
                                    label="📊 Metadata JSON (.json)",
                                    data=meta_path.read_text(encoding="utf-8"),
                                    file_name=meta_path.name,
                                    mime="application/json",
                                    key=f"dl_meta_{idx}",
                                    use_container_width=True,
                                )

            else:
                with st.chat_message("assistant"):
                    st.warning(f"Report file `{path.name}` not found or still generating...")

    # ── LIVE SWARM STEPPER (Non-blocking fragment when active) ──────────
    if st.session_state.get("is_researching"):
        _render_live_stepper_fragment(user_id)

    # ── DOCKED BOTTOM PROMPT BAR ───────────────────────────────────────
    chat_prompt = st.chat_input(
        "Enter academic topic, paper claim, or research question...",
        key="main_chat_input",
    )
    pending_prompt = st.session_state.pop("pending_query", "")
    submitted_prompt = chat_prompt or pending_prompt

    if submitted_prompt and submitted_prompt.strip():
        clean_prompt = submitted_prompt.strip()
        if st.session_state.get("mode") == "General AI":
            st.session_state["chat_history"].append({"type": "user", "content": clean_prompt})
            with st.chat_message("user"):
                st.markdown(
                    f'<div class="user-prompt-bubble">{html.escape(clean_prompt, quote=True)}</div>',
                    unsafe_allow_html=True,
                )
            st.session_state["chat_history"].append({"type": "assistant", "content": ""})
            with st.chat_message("assistant"):
                placeholder = st.empty()
                full_resp = ""
                selected_model = st.session_state.get("ai_model", "qwen/qwen3.8-27b")
                try:
                    for chunk in trigger_general_ai(
                        clean_prompt,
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
                resp_data = trigger_research(clean_prompt, user_id)
                st.session_state["chat_history"].append({"type": "user", "content": f"Research: {clean_prompt}"})
                st.session_state["last_query"] = clean_prompt
                st.session_state["is_researching"] = True
                st.session_state["active_task_id"] = resp_data.get("task_id")
                st.session_state["poll_count"] = 0
                st.toast("🚀 Swarm activated! Gathering and synthesizing sources...")
                st.rerun()
            except Exception as e:
                st.session_state["last_query"] = None
                st.error(f"Research request rejected: {e}")


if __name__ == "__main__":
    main()
