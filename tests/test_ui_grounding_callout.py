from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from streamlit_app import (
    FAVICON_PATH,
    LOGO_PATH,
    _read_report_meta_summary,
    build_login_status_badges,
    extract_grounding_callout,
    get_logo_data_uri,
    get_system_status_summary,
    render_brand_wordmark,
    render_grounding_callout_html,
    render_logo_img,
)


def test_extract_grounding_callout_parses_not_grounded_report():
    md = (
        "# Research Synthesis: ai security\n\n"
        "> [!NOTE]\n"
        "> ### 🛡️ Report Grounding Check\n"
        "> - **Grounding Status:** 🔴 **NOT GROUNDED** — *0 of 2 cited claims entailed.*\n"
        "> - **Support Rate:** 0% of checked claims entailed by their cited source (0/2)\n"
        "> * Claim 1: neutral\n\n"
        "1. 📌 **Executive Summary**\n"
        "Body paragraph.\n"
    )
    callout, remainder = extract_grounding_callout(md)

    assert callout is not None
    assert callout["title"] == "# Research Synthesis: ai security"
    assert callout["heading"] == "Report Grounding Check"
    assert callout["tone"] == "danger"
    assert len(callout["items"]) == 2
    assert callout["sub_items"] == ["Claim 1: neutral"]
    assert "[!NOTE]" not in remainder
    assert remainder.startswith("1. 📌 **Executive Summary**")


def test_extract_grounding_callout_tones():
    grounded_md = (
        "> [!NOTE]\n"
        "> ### 🛡️ Report Grounding Check\n"
        "> - **Grounding Status:** 🟢 **GROUNDED**\n\n"
        "Content.\n"
    )
    partial_md = (
        "> [!NOTE]\n"
        "> ### 🛡️ Report Grounding Check\n"
        "> - **Grounding Status:** 🟡 **PARTIALLY GROUNDED**\n\n"
        "Content.\n"
    )
    contradict_md = (
        "> [!NOTE]\n"
        "> ### 🛡️ Scholarly Verification\n"
        "> - **Status:** CONTRADICTIONS DETECTED\n\n"
        "Content.\n"
    )
    unrelated_md = "> [!NOTE]\n> Regular note block.\n\nBody.\n"

    c1, _ = extract_grounding_callout(grounded_md)
    c2, _ = extract_grounding_callout(partial_md)
    c3, _ = extract_grounding_callout(contradict_md)
    c4, rem4 = extract_grounding_callout(unrelated_md)

    assert c1 is not None and c1["tone"] == "success"
    assert c2 is not None and c2["tone"] == "warning"
    assert c3 is not None and c3["tone"] == "danger"
    assert c4 is None
    assert rem4 == unrelated_md


def test_render_grounding_callout_html_escapes_xss():
    callout = {
        "heading": "<script>alert(1)</script>Report Check",
        "tone": "danger",
        "items": ["**Status:** <img src=x onerror=alert(1)>"],
        "sub_items": ["*Note* `<b>tag</b>`"],
    }
    rendered = render_grounding_callout_html(callout)

    assert "<script>" not in rendered
    assert "<img " not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "<strong>Status:</strong>" in rendered
    assert "<em>Note</em>" in rendered
    assert "<code>&lt;b&gt;tag&lt;/b&gt;</code>" in rendered


def test_get_system_status_summary_states():
    mock_db = MagicMock()

    with patch("streamlit_app.SessionLocal", return_value=mock_db):
        resp_ok = MagicMock(status_code=200, headers={"content-type": "application/json"})
        resp_ok.json.return_value = {"bus_connected": True, "mode": "distributed-workers"}
        with patch("streamlit_app.requests.get", return_value=resp_ok):
            status = get_system_status_summary("http://api:8000")
            assert status["gateway"] == {"label": "Online", "dot": "green"}
            assert status["swarm"] == {"label": "Connected (RMQ)", "dot": "green"}
            assert status["cache"] == {"label": "Active (WAL)", "dot": "green"}

        resp_connecting = MagicMock(status_code=200, headers={"content-type": "application/json"})
        resp_connecting.json.return_value = {"bus_connected": False, "mode": "distributed-workers"}
        with patch("streamlit_app.requests.get", return_value=resp_connecting):
            status = get_system_status_summary("http://api:8000")
            assert status["gateway"] == {"label": "Online", "dot": "green"}
            assert status["swarm"] == {"label": "Connecting", "dot": "amber"}

        resp_503 = MagicMock(status_code=503, headers={"content-type": "application/json"})
        resp_503.json.return_value = {}
        with patch("streamlit_app.requests.get", return_value=resp_503):
            status = get_system_status_summary("http://api:8000")
            assert status["gateway"] == {"label": "Initializing", "dot": "amber"}
            assert status["swarm"] == {"label": "Reconnecting", "dot": "amber"}

        with patch("streamlit_app.requests.get", side_effect=requests.RequestException("down")):
            status = get_system_status_summary("http://api:8000")
            assert status["gateway"] == {"label": "Offline", "dot": "red"}
            assert status["swarm"] == {"label": "Unavailable", "dot": "red"}


def test_read_report_meta_summary_reads_sidecar(tmp_path):
    md_file = tmp_path / "report_1.md"
    md_file.write_text("# Report", encoding="utf-8")
    meta_file = tmp_path / "report_1.meta.json"
    meta_file.write_text('{"sources_count": 7, "checksum": "abc123"}', encoding="utf-8")

    summary = _read_report_meta_summary(str(md_file))
    assert summary["sources_count"] == 7
    assert summary["checksum"] == "abc123"
    assert _read_report_meta_summary(str(tmp_path / "missing.md")) == {}


def test_build_login_status_badges_reflects_real_health():
    online_rmq = {
        "gateway": {"label": "Online", "dot": "green"},
        "swarm": {"label": "Connected (RMQ)", "dot": "green"},
        "details": {"agents_active": 7, "mode": "distributed-workers", "orchestrator_ready": True},
    }
    left, right = build_login_status_badges(online_rmq)
    assert left == {"label": "7/7 Agent Workers Online", "tone": "green"}
    assert right == {"label": "RabbitMQ Active", "icon": "🐰", "tone": "active"}

    in_proc = {
        "gateway": {"label": "Online", "dot": "green"},
        "swarm": {"label": "In-Process", "dot": "green"},
        "details": {"agents_active": 0, "mode": "in-process", "orchestrator_ready": True},
    }
    left_ip, right_ip = build_login_status_badges(in_proc)
    assert left_ip == {"label": "Swarm Gateway Online", "tone": "green"}
    assert right_ip == {"label": "In-Process Swarm", "icon": "⚡", "tone": "active"}

    offline = {
        "gateway": {"label": "Offline", "dot": "red"},
        "swarm": {"label": "Unavailable", "dot": "red"},
        "details": {"agents_active": None, "mode": "distributed-workers", "orchestrator_ready": False},
    }
    left_off, right_off = build_login_status_badges(offline)
    assert left_off == {"label": "API Gateway Offline", "tone": "offline"}
    assert right_off == {"label": "Broker Offline", "icon": "🔌", "tone": "offline"}


def test_brand_logo_assets_and_helpers():
    assert LOGO_PATH.exists()
    assert FAVICON_PATH.exists()
    uri = get_logo_data_uri()
    assert uri.startswith("data:image/png;base64,")

    img_html = render_logo_img(36)
    assert f'src="{uri}"' in img_html
    assert 'width="36" height="36"' in img_html

    wordmark = render_brand_wordmark()
    assert "Sentinel" in wordmark and "ARC" in wordmark


def test_docker_copies_assets_and_ui_keeps_sidebar_toggle_and_sticky_topbar():
    dockerfile = (Path(__file__).resolve().parents[1] / "docker" / "streamlit.Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "COPY assets/ ./assets/" in dockerfile

    ui_src = (Path(__file__).resolve().parents[1] / "streamlit_app.py").read_text(encoding="utf-8")
    assert "sa-topbar-marker" in ui_src
    assert "position: sticky !important;" in ui_src
    assert '[data-testid="stExpandSidebarButton"]' in ui_src

