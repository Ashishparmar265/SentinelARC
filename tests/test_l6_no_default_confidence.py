"""Tests for L6: no default 0.85/0.88 confidence when nothing was verified."""

from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent, build_grounding_banner
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload


async def test_grounding_checker_with_no_evidence_returns_none_and_unverified(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    await agent._perform_grounding_check({
        "task_id": "t_l6_empty",
        "report_content": "# Research Synthesis: Empty\n\n## 1. Summary\nNothing cited here.",
        "sources": [],
    })

    msgs = fake_bus.messages_to("orchestrator")
    data_msgs = [m for m in msgs if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(data_msgs) == 1
    gc = data_msgs[0].payload["data"]
    assert gc["summary"]["overall_confidence"] is None
    assert gc["summary"]["checked_claims"] == 0
    assert gc["sources_analyzed_count"] == 0
    assert "unverified" in gc["summary"]["grounding_status"].lower()


async def test_orchestrator_handles_none_confidence_without_defaulting_085(fake_bus):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start_research("dark energy", user_id=2, task_id="t_l6_orch")
    orch.active_workflows["t_l6_orch"]["synthesis_report"] = {"report_content": "# Report", "word_count": 2}
    fake_bus.clear()

    await orch.handle_message(ACPMessage(
        sender_id="fact_checker_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="grounding_check_results",
            data={"summary": {"grounding_status": "UNVERIFIED", "overall_confidence": None}},
            task_id="t_l6_orch",
        ).model_dump(),
    ))

    save_msgs = fake_bus.messages_to("file_save_agent")
    assert len(save_msgs) == 1
    assert save_msgs[0].payload["task_data"]["grounding_summary"]["overall_confidence"] is None


def test_grounding_banner_reflects_unverified_and_never_defaults_88():
    banner_none = build_grounding_banner({
        "summary": {
            "overall_confidence": None,
            "supported_claims": 0,
            "unsupported_claims": 1,
            "contradicted_claims": 0,
            "checked_claims": 0,
            "total_claims": 1,
            "grounding_status": "UNVERIFIED",
        },
        "claims_processed": [],
    })
    assert "unverified" in banner_none.lower()
    assert "88%" not in banner_none
    assert "85%" not in banner_none

    banner_empty = build_grounding_banner({})
    assert "unverified" in banner_empty.lower()
    assert "88%" not in banner_empty
