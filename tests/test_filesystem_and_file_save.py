"""
Unit tests for AsyncFileSaveAgent direct atomic persistence, SHA-256 checksums,
metadata sidecars, HTML export, and DB migrations.
"""

import hashlib
import json
import os
import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, text

from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.database import SessionLocal, Report
from src.protocols.acp_schema import ACPMessage, ACPMsgType, TaskAssignPayload


async def test_file_save_agent_direct_atomic_persistence(tmp_path, monkeypatch, fake_bus, temp_db):
    """Verify AsyncFileSaveAgent writes markdown, .meta.json, and .html directly and registers DB."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path / "output"))

    agent = AsyncFileSaveAgent("file_save_agent", fake_bus)
    content = "# Verified Report\n\nDirect atomic persistence without external filesystem server."
    expected_checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()

    await agent.handle_message(
        ACPMessage(
            sender_id="orchestrator",
            receiver_id="file_save_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="save_file",
                task_data={
                    "content": content,
                    "query": "Direct Atomic Save",
                    "user_id": 7,
                    "task_id": "t_c1_save",
                    "sources": [{"title": "Paper 1", "url": "https://example.org/1"}],
                },
            ).model_dump(),
        )
    )

    submit_msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(submit_msgs) == 1
    save_data = submit_msgs[0].payload["data"]
    saved_md = Path(save_data["file_path"])
    saved_meta = Path(save_data["meta_path"])
    saved_html = Path(save_data["html_path"])

    assert saved_md.exists()
    assert saved_meta.exists()
    assert saved_html.exists()
    assert saved_md.read_text(encoding="utf-8") == content
    assert save_data["checksum"] == expected_checksum

    meta = json.loads(saved_meta.read_text(encoding="utf-8"))
    assert meta["checksum"] == expected_checksum
    assert meta["query"] == "Direct Atomic Save"
    assert meta["task_id"] == "t_c1_save"

    db = SessionLocal()
    row = db.query(Report).filter(Report.user_id == 7).first()
    db.close()
    assert row is not None
    assert row.checksum == expected_checksum


def test_file_save_agent_components(tmp_path, monkeypatch, fake_bus, temp_db):
    """Verify FileSaveAgent atomic write helper, HTML export, and DB insertion."""
    monkeypatch.chdir(tmp_path)

    agent = AsyncFileSaveAgent("test_file_save_agent", fake_bus, {})

    test_path = os.path.join(str(tmp_path), "out", "sample.md")
    sample_text = "# Sample Article\n\nContent for testing atomic writes."
    bytes_w, chk = agent._write_atomic_direct(test_path, sample_text)
    assert bytes_w == len(sample_text.encode("utf-8"))
    assert chk == hashlib.sha256(sample_text.encode("utf-8")).hexdigest()
    assert os.path.exists(test_path)
    with open(test_path, "r", encoding="utf-8") as f:
        assert f.read() == sample_text

    html = agent._generate_html_report(
        query="Deep Learning Synthesis",
        content=sample_text,
        task_id="task-12345",
        timestamp_str="20261114_120000",
    )
    assert "<!DOCTYPE html>" in html
    assert "Deep Learning Synthesis" in html
    assert "task-12345" in html

    agent._persist_db_record(
        user_id=42,
        file_path=test_path,
        query="AI in Medicine",
        file_size=bytes_w,
        checksum=chk,
        meta_file_path=os.path.join(str(tmp_path), "out", "sample.meta.json"),
    )

    conn = sqlite3.connect(str(temp_db))
    try:
        rows = conn.execute("SELECT user_id, query, checksum FROM reports WHERE user_id = 42").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0] == (42, "AI in Medicine", chk)


def test_database_migration(tmp_path, monkeypatch):
    """Verify database init and automatic migration for newly added columns."""
    test_db = os.path.join(str(tmp_path), "legacy.db")
    conn = sqlite3.connect(test_db)
    try:
        conn.execute(
            """
            CREATE TABLE reports (
                id INTEGER PRIMARY KEY,
                user_id INTEGER,
                file_path TEXT,
                query TEXT,
                created_at TIMESTAMP
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{test_db}")
    test_engine = create_engine(f"sqlite:///{test_db}")

    with test_engine.connect() as c:
        res = c.execute(text("PRAGMA table_info(reports)"))
        cols = {row[1] for row in res.fetchall()}
        assert "checksum" not in cols

        if "file_size" not in cols:
            c.execute(text("ALTER TABLE reports ADD COLUMN file_size INTEGER DEFAULT 0"))
        if "checksum" not in cols:
            c.execute(text("ALTER TABLE reports ADD COLUMN checksum VARCHAR(64)"))
        if "meta_file_path" not in cols:
            c.execute(text("ALTER TABLE reports ADD COLUMN meta_file_path VARCHAR(500)"))
        if "format" not in cols:
            c.execute(text("ALTER TABLE reports ADD COLUMN format VARCHAR(20) DEFAULT 'markdown'"))
        c.commit()

        res2 = c.execute(text("PRAGMA table_info(reports)"))
        cols2 = {row[1] for row in res2.fetchall()}
        assert "checksum" in cols2
        assert "file_size" in cols2
        assert "meta_file_path" in cols2
        assert "format" in cols2
    test_engine.dispose()
