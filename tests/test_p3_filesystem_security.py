"""Part 3: AsyncFileSaveAgent path boundary security tests (traversal, absolute, symlinks)."""

import os

from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, TaskAssignPayload


async def test_file_save_rejects_traversal_absolute_and_symlinks(tmp_path, monkeypatch, fake_bus, temp_db):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    symlink_file = allowed / "link_to_secret.txt"
    os.symlink(outside_file, symlink_file)

    symlink_dir = allowed / "link_to_outside_dir"
    os.symlink(outside, symlink_dir)

    monkeypatch.setenv("ALLOWED_ROOTS", str(allowed))
    agent = AsyncFileSaveAgent("file_save_agent", fake_bus)

    traversal_file = str(allowed / ".." / "outside" / "secret.txt")
    abs_file = str(outside_file)
    sym_file = str(symlink_file)
    sym_nested = str(symlink_dir / "secret.txt")

    for bad_path in (traversal_file, abs_file, sym_file, sym_nested, str(allowed)):
        assert agent._is_path_allowed(bad_path) is False, f"Should reject {bad_path}"
        fake_bus.clear()
        await agent.handle_message(
            ACPMessage(
                sender_id="orchestrator",
                receiver_id="file_save_agent",
                msg_type=ACPMsgType.TASK_ASSIGN,
                payload=TaskAssignPayload(
                    task_type="save_file",
                    task_data={
                        "content": "pwned",
                        "file_path": bad_path,
                        "query": "evil",
                        "user_id": 1,
                        "task_id": "t_bad_path",
                    },
                ).model_dump(),
            )
        )
        statuses = [m.payload["status"] for m in fake_bus.messages if m.msg_type == ACPMsgType.STATUS_UPDATE]
        assert any("file_save_failed" in s for s in statuses), f"Expected failure status for {bad_path}"

    assert outside_file.read_text(encoding="utf-8") == "top-secret"
    assert agent._is_path_allowed(str(allowed / "reports" / "1" / "ok.md")) is True
