"""Tests for L3: persisted workflows table, stage watchdog timeouts, and failure fallbacks."""

import pytest
from freezegun import freeze_time

import src.database as db_mod
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload, StatusUpdatePayload


def test_workflow_table_exists_and_persists_transitions(fake_bus):
    assert hasattr(db_mod, "Workflow")


async def test_workflow_persists_all_stage_transitions(fake_bus, temp_db):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start_research("transformer quantization", user_id=7, task_id="task_l3_happy")

    db = db_mod.SessionLocal()
    row = db.query(db_mod.Workflow).filter_by(task_id="task_l3_happy").first()
    assert row is not None
    assert row.user_id == 7
    assert row.query == "transformer quantization"
    assert row.status == "in_progress"
    assert row.stage == "search"
    db.close()

    # Search -> Extraction
    await orch.handle_message(ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="search_results",
            data={"results": [{"title": "Paper A", "url": "https://example.org/a", "abstract": "abs"}]},
            task_id="task_l3_happy",
        ).model_dump(),
    ))
    db = db_mod.SessionLocal()
    assert db.query(db_mod.Workflow).filter_by(task_id="task_l3_happy").first().stage == "extraction"
    db.close()

    # Extraction -> Synthesis
    await orch.handle_message(ACPMessage(
        sender_id="extraction_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="extracted_content_batch",
            data={"items": [{"title": "Paper A", "url": "https://example.org/a", "content": "text"}]},
            task_id="task_l3_happy",
        ).model_dump(),
    ))
    db = db_mod.SessionLocal()
    assert db.query(db_mod.Workflow).filter_by(task_id="task_l3_happy").first().stage == "synthesis"
    db.close()

    # Synthesis -> Grounding Check
    await orch.handle_message(ACPMessage(
        sender_id="synthesis_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="synthesis_report",
            data={"report_content": "# Report", "word_count": 2},
            task_id="task_l3_happy",
        ).model_dump(),
    ))
    db = db_mod.SessionLocal()
    assert db.query(db_mod.Workflow).filter_by(task_id="task_l3_happy").first().stage == "grounding_check"
    db.close()

    # Grounding Check -> Save
    await orch.handle_message(ACPMessage(
        sender_id="fact_checker_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="grounding_check_results",
            data={"summary": {"overall_confidence": 0.9}, "claims_processed": [], "grounded_report": "# Report"},
            task_id="task_l3_happy",
        ).model_dump(),
    ))
    db = db_mod.SessionLocal()
    assert db.query(db_mod.Workflow).filter_by(task_id="task_l3_happy").first().stage == "save"
    db.close()

    # Save -> Completed
    await orch.handle_message(ACPMessage(
        sender_id="file_save_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="file_save_result",
            data={"file_path": "output/reports/7/r.md"},
            task_id="task_l3_happy",
        ).model_dump(),
    ))
    db = db_mod.SessionLocal()
    row = db.query(db_mod.Workflow).filter_by(task_id="task_l3_happy").first()
    assert row.status == "completed"
    db.close()


async def test_failure_at_extraction_saves_fallback_and_keeps_failed_status(fake_bus):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start_research("graph neural networks", user_id=3, task_id="task_l3_fail")

    await orch.handle_message(ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="search_results",
            data={"results": [{"title": "GNN Paper", "url": "https://example.org/gnn", "abstract": "GNN details"}]},
            task_id="task_l3_fail",
        ).model_dump(),
    ))

    fake_bus.clear()
    await orch.handle_message(ACPMessage(
        sender_id="extraction_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.STATUS_UPDATE,
        payload=StatusUpdatePayload(
            status="extraction_failed: PDF parser crash",
            progress=0.0,
            task_id="task_l3_fail",
        ).model_dump(),
    ))

    # Fallback report must be dispatched to file_save_agent
    save_msgs = fake_bus.messages_to("file_save_agent")
    assert len(save_msgs) == 1
    assert "GNN Paper" in save_msgs[0].payload["task_data"]["content"]

    db = db_mod.SessionLocal()
    row = db.query(db_mod.Workflow).filter_by(task_id="task_l3_fail").first()
    assert row.status == "failed"
    assert "PDF parser crash" in (row.error or "")
    db.close()

    # When fallback save finishes, status must remain failed (not overwritten to completed)
    await orch.handle_message(ACPMessage(
        sender_id="file_save_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="file_save_result",
            data={"file_path": "output/reports/3/fallback.md"},
            task_id="task_l3_fail",
        ).model_dump(),
    ))
    db = db_mod.SessionLocal()
    assert db.query(db_mod.Workflow).filter_by(task_id="task_l3_fail").first().status == "failed"
    db.close()


async def test_watchdog_stage_timeout_env_configurable_and_fallback(fake_bus, monkeypatch):
    monkeypatch.setenv("STAGE_TIMEOUT_SEARCH", "10")
    with freeze_time("2026-05-01 00:00:00") as frozen:
        orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
        await orch.start_research("diffusion models", user_id=5, task_id="task_l3_timeout")

        # At t+9s, not timed out
        frozen.move_to("2026-05-01 00:00:09")
        await orch.check_stage_timeouts()
        assert orch.active_workflows["task_l3_timeout"]["status"] == "in_progress"

        # At t+11s, search stage times out and triggers fallback report save
        frozen.move_to("2026-05-01 00:00:11")
        fake_bus.clear()
        await orch.check_stage_timeouts()

        assert orch.active_workflows["task_l3_timeout"]["status"] == "timed_out"
        save_msgs = fake_bus.messages_to("file_save_agent")
        assert len(save_msgs) == 1
        assert "diffusion models" in save_msgs[0].payload["task_data"]["content"]

        db = db_mod.SessionLocal()
        row = db.query(db_mod.Workflow).filter_by(task_id="task_l3_timeout").first()
        assert row.status == "timed_out"
        assert "search" in (row.error or "").lower()
        db.close()
