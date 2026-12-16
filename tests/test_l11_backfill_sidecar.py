"""Tests for L11: _backfill_reports_from_disk reads query from .meta.json sidecar."""

import json
from pathlib import Path

import streamlit_app
from src.database import Report, SessionLocal


def test_backfill_reads_meta_json_and_falls_back_to_unknown_query(tmp_path, temp_db):
    reports_root = tmp_path / "reports"
    user_dir = reports_root / "5"
    user_dir.mkdir(parents=True)

    f1 = user_dir / "research_report_20260701_010000_a.md"
    f1.write_text("# Report A", encoding="utf-8")
    f1.with_suffix(".meta.json").write_text(
        json.dumps({"query": "Real sidecar query", "user_id": 5}),
        encoding="utf-8",
    )

    f2 = user_dir / "research_report_20260701_010001_b.md"
    f2.write_text("# Report B", encoding="utf-8")

    # Corrupt sidecar should also fall back safely
    f3 = user_dir / "research_report_20260701_010002_c.md"
    f3.write_text("# Report C", encoding="utf-8")
    f3.with_suffix(".meta.json").write_text("{bad json", encoding="utf-8")

    streamlit_app._backfill_reports_from_disk(user_id=5, reports_dir=reports_root)

    db = SessionLocal()
    rows = {Path(r.file_path).name: r.query for r in db.query(Report).filter(Report.user_id == 5).all()}
    db.close()

    assert rows["research_report_20260701_010000_a.md"] == "Real sidecar query"
    assert rows["research_report_20260701_010001_b.md"] == "(unknown query)"
    assert rows["research_report_20260701_010002_c.md"] == "(unknown query)"


def test_streamlit_does_not_pass_last_query_to_backfill():
    src_text = (Path(__file__).resolve().parent.parent / "streamlit_app.py").read_text(encoding="utf-8")
    assert '_backfill_reports_from_disk(st.session_state.get("last_query"' not in src_text
