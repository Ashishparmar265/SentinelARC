"""Tests for B3: ignore late results when workflow status != 'in_progress'."""

import logging
from datetime import datetime, timedelta, timezone

import pytest

from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload


@pytest.mark.asyncio
async def test_late_search_results_after_timeout_does_not_restart_pipeline(
    fake_bus, caplog
):
    """After a timeout, late search_results must be ignored and not trigger extraction."""
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    task_id = "t_b3_timeout"
    await orch.start_research("late results topic", user_id=6, task_id=task_id)
    orch.active_workflows[task_id]["stage_started_at"] = datetime.now(
        timezone.utc
    ) - timedelta(seconds=999)

    await orch.check_stage_timeouts()
    assert orch.active_workflows[task_id]["status"] == "timed_out"

    fake_bus.clear()
    late_msg = ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        task_id=task_id,
        payload=DataSubmitPayload(
            data_type="search_results",
            task_id=task_id,
            data={
                "task_id": task_id,
                "results": [
                    {
                        "title": "Late Paper",
                        "url": "https://example.org/late",
                        "doi": "10.1000/late",
                    }
                ],
                "query": "late results topic",
                "search_failed": False,
            },
        ).model_dump(),
    )

    with caplog.at_level(logging.INFO, logger="src.agents.async_orchestrator"):
        await orch.handle_message(late_msg)

    assert fake_bus.messages_to("extraction_agent") == []
    assert fake_bus.messages == []
    assert any(
        "timed_out" in rec.message and task_id in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_status", ["timed_out", "failed", "cancelled", "completed"]
)
async def test_all_stage_handlers_ignore_non_in_progress_workflows(
    fake_bus, caplog, terminal_status
):
    """All five pipeline handlers ignore workflows whose status is not 'in_progress'."""
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    task_id = f"t_b3_{terminal_status}"
    await orch.start_research("handler guard topic", user_id=7, task_id=task_id)
    orch.active_workflows[task_id]["status"] = terminal_status
    orch.active_workflows[task_id]["search_results"] = [
        {"title": "Existing", "url": "https://example.org/1"}
    ]
    orch.active_workflows[task_id]["extracted_content"] = [
        {"title": "Existing", "url": "https://example.org/1", "text": "body"}
    ]
    orch.active_workflows[task_id]["fact_check_results"] = {
        "summary": {"overall_confidence": 0.8}
    }
    fake_bus.clear()

    with caplog.at_level(logging.INFO, logger="src.agents.async_orchestrator"):
        await orch._handle_search_results(
            DataSubmitPayload(
                data_type="search_results",
                task_id=task_id,
                data={"results": [{"title": "New", "url": "https://example.org/2"}]},
            ),
            sender_id="search_agent",
            task_id=task_id,
        )
        await orch._handle_extracted_batch(
            DataSubmitPayload(
                data_type="extracted_content_batch",
                task_id=task_id,
                data={"items": [{"title": "Doc", "text": "hello"}]},
            ),
            sender_id="extraction_agent",
            task_id=task_id,
        )
        await orch._handle_grounding_check_results(
            DataSubmitPayload(
                data_type="grounding_check_results",
                task_id=task_id,
                data={"summary": {"overall_confidence": 0.9}},
            ),
            sender_id="fact_checker_agent",
            task_id=task_id,
        )
        await orch._assign_synthesis_task(task_id)
        await orch._handle_synthesis_report(
            DataSubmitPayload(
                data_type="synthesis_report",
                task_id=task_id,
                data={"report_content": "# Report", "word_count": 2},
            ),
            sender_id="synthesis_agent",
            task_id=task_id,
        )

    assert fake_bus.messages == []
    assert orch.active_workflows[task_id]["status"] == terminal_status
    ignored_logs = [
        rec.message
        for rec in caplog.records
        if terminal_status in rec.message and task_id in rec.message
    ]
    assert len(ignored_logs) >= 5
