"""Tests for L2: orchestrator ignores unknown/missing task_ids with a warning."""

import pytest

from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload, StatusUpdatePayload


@pytest.mark.parametrize(
    "data_type,data",
    [
        ("search_results", {"results": [{"title": "Paper", "url": "https://example.org"}], "query": "q"}),
        ("extracted_content_batch", {"items": [{"title": "Paper", "content": "text"}]}),
        ("fact_check_results", {"summary": {"overall_confidence": 0.9}, "claims_processed": []}),
        ("synthesis_report", {"report_content": "# Report", "word_count": 2}),
        ("file_save_result", {"file_path": "output/reports/1/r.md"}),
    ],
)
async def test_result_handlers_ignore_unknown_task_id(data_type, data, fake_bus, caplog):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    msg = ACPMessage(
        sender_id="worker",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type=data_type,
            data=data,
            task_id="unknown_task_999",
        ).model_dump(),
    )

    with caplog.at_level("WARNING"):
        await orch.handle_message(msg)

    assert len(orch.active_workflows) == 0
    assert len(fake_bus.messages) == 0
    assert "unknown" in caplog.text.lower() or "unknown_task_999" in caplog.text


async def test_result_handler_ignores_missing_task_id(fake_bus, caplog):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    msg = ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="search_results",
            data={"results": [{"title": "Paper"}]},
            task_id=None,
        ).model_dump(),
    )

    with caplog.at_level("WARNING"):
        await orch.handle_message(msg)

    assert len(orch.active_workflows) == 0
    assert len(fake_bus.messages) == 0
    assert "warning" in [r.levelname.lower() for r in caplog.records]


async def test_failure_status_and_get_status_ignore_unknown_task_id(fake_bus, caplog):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    msg = ACPMessage(
        sender_id="synthesis_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.STATUS_UPDATE,
        payload=StatusUpdatePayload(
            status="synthesis_failed: boom",
            progress=0.0,
            task_id="ghost_task",
        ).model_dump(),
    )
    with caplog.at_level("WARNING"):
        await orch.handle_message(msg)

    assert len(orch.active_workflows) == 0
    assert len(fake_bus.messages) == 0

    status = orch.get_workflow_status("ghost_task")
    assert len(orch.active_workflows) == 0
    assert status.get("status") == "unknown"
