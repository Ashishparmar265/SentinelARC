"""Tests for L1: never assign orphaned reports to user 1 on invalid user_id."""

import sqlite3

import pytest

from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.protocols.acp_schema import ACPMsgType


@pytest.mark.parametrize("bad_uid", [0, -1, None, "invalid", True])
def test_persist_db_record_rejects_invalid_user_id(bad_uid, fake_bus, temp_db, caplog):
    agent = AsyncFileSaveAgent("file_save_agent", fake_bus, {})
    with caplog.at_level("ERROR"):
        ok = agent._persist_db_record(
            user_id=bad_uid,
            file_path="output/reports/0/test.md",
            query="Orphaned query",
        )
    assert ok is False
    assert "user_id" in caplog.text.lower()

    conn = sqlite3.connect(str(temp_db))
    count = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
    conn.close()
    assert count == 0


async def test_save_file_securely_sends_failure_on_invalid_user_id(tmp_path, monkeypatch, fake_bus, temp_db):
    monkeypatch.chdir(tmp_path)
    agent = AsyncFileSaveAgent("file_save_agent", fake_bus, {})

    await agent._save_file_securely({
        "task_id": "task_orphan_1",
        "user_id": 0,
        "query": "Orphaned research",
        "content": "# Report\n\nContent",
        "file_path": str(tmp_path / "orphan.md"),
    })

    conn = sqlite3.connect(str(temp_db))
    count = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
    conn.close()
    assert count == 0

    status_msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.STATUS_UPDATE]
    assert any("failed" in m.payload.get("status", "").lower() for m in status_msgs)
    data_msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert not data_msgs
