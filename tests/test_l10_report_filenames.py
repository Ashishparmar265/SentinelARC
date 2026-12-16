"""Tests for L10: same-second reports get unique filenames using task_id/short uuid."""

from pathlib import Path

from freezegun import freeze_time

from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.database import Report, SessionLocal


async def test_same_second_reports_do_not_overwrite_each_other(tmp_path, monkeypatch, fake_bus, temp_db):
    monkeypatch.chdir(tmp_path)
    agent = AsyncFileSaveAgent("file_save_agent", fake_bus, {})

    with freeze_time("2026-07-01 12:00:00"):
        await agent._save_file_securely({
            "task_id": "t_one",
            "user_id": 1,
            "query": "First query",
            "content": "# First Report",
        })
        await agent._save_file_securely({
            "task_id": "t_two",
            "user_id": 1,
            "query": "Second query",
            "content": "# Second Report",
        })

    report_dir = Path("output/reports/1")
    md_files = sorted(report_dir.glob("research_report_*.md"))
    assert len(md_files) == 2
    contents = {p.read_text(encoding="utf-8") for p in md_files}
    assert contents == {"# First Report", "# Second Report"}

    db = SessionLocal()
    assert db.query(Report).filter(Report.user_id == 1).count() == 2
    db.close()
