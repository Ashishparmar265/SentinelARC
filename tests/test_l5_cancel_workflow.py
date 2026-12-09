"""Tests for L5: Stop button sets workflow cancelled and orchestrator drops further messages."""

import pytest

import src.database as db_mod
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload, StatusUpdatePayload
import streamlit_app


async def test_cancel_workflow_and_orchestrator_drops_further_messages(fake_bus, temp_db):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start_research("federated learning", user_id=4, task_id="task_l5_cancel")
    fake_bus.clear()

    # Multi-tenant guard: another user cannot cancel user 4's workflow
    assert streamlit_app.cancel_workflow(user_id=99, task_id="task_l5_cancel") is False

    # User 4 clicks Stop -> sets workflow to cancelled in DB
    assert streamlit_app.cancel_workflow(user_id=4, task_id="task_l5_cancel") is True

    db = db_mod.SessionLocal()
    row = db.query(db_mod.Workflow).filter_by(task_id="task_l5_cancel").first()
    assert row.status == "cancelled"
    db.close()

    # Orchestrator receives late search_results, extracted_batch, fact_check, synthesis, failure status
    late_messages = [
        ACPMessage(
            sender_id="search_agent",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.DATA_SUBMIT,
            payload=DataSubmitPayload(
                data_type="search_results",
                data={"results": [{"title": "Paper", "url": "https://example.org"}]},
                task_id="task_l5_cancel",
            ).model_dump(),
        ),
        ACPMessage(
            sender_id="extraction_agent",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.DATA_SUBMIT,
            payload=DataSubmitPayload(
                data_type="extracted_content_batch",
                data={"items": [{"title": "Paper", "content": "text"}]},
                task_id="task_l5_cancel",
            ).model_dump(),
        ),
        ACPMessage(
            sender_id="fact_checker_agent",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.DATA_SUBMIT,
            payload=DataSubmitPayload(
                data_type="fact_check_results",
                data={"summary": {"overall_confidence": 0.9}, "claims_processed": []},
                task_id="task_l5_cancel",
            ).model_dump(),
        ),
        ACPMessage(
            sender_id="synthesis_agent",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.DATA_SUBMIT,
            payload=DataSubmitPayload(
                data_type="synthesis_report",
                data={"report_content": "# Report", "word_count": 2},
                task_id="task_l5_cancel",
            ).model_dump(),
        ),
        ACPMessage(
            sender_id="extraction_agent",
            receiver_id="orchestrator",
            msg_type=ACPMsgType.STATUS_UPDATE,
            payload=StatusUpdatePayload(
                status="extraction_failed: late err",
                progress=0.0,
                task_id="task_l5_cancel",
            ).model_dump(),
        ),
    ]

    for msg in late_messages:
        await orch.handle_message(msg)

    assert len(fake_bus.messages) == 0
    db = db_mod.SessionLocal()
    assert db.query(db_mod.Workflow).filter_by(task_id="task_l5_cancel").first().status == "cancelled"
    db.close()
