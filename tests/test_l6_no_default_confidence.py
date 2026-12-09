"""Tests for L6: no default 0.85/0.88 confidence when nothing was verified."""

from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload


async def test_fact_checker_with_no_evidence_returns_none_and_unverified(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    await agent._perform_fact_check({
        "task_id": "t_l6_empty",
        "sources": [],
        "claims": [],
        "source_content": "",
    })

    msgs = fake_bus.messages_to("orchestrator")
    data_msgs = [m for m in msgs if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(data_msgs) == 1
    fc = data_msgs[0].payload["data"]
    assert fc["summary"]["overall_confidence"] is None
    assert fc["summary"]["total_claims"] == 0
    assert fc["sources_analyzed_count"] == 0
    assert "unverified" in fc["summary"]["consensus_status"].lower()


async def test_orchestrator_handles_none_and_missing_confidence_without_defaulting_085(fake_bus):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start_research("dark energy", user_id=2, task_id="t_l6_orch")
    # Exhaust retry so we test synthesis dispatch directly
    orch.active_workflows["t_l6_orch"]["search_retries"] = 1
    fake_bus.clear()

    await orch.handle_message(ACPMessage(
        sender_id="fact_checker_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="fact_check_results",
            data={"summary": {"consensus_status": "UNVERIFIED", "overall_confidence": None}},
            task_id="t_l6_orch",
        ).model_dump(),
    ))

    synth_msgs = fake_bus.messages_to("synthesis_agent")
    assert len(synth_msgs) == 1
    assert synth_msgs[0].payload["task_data"]["fact_check_results"]["summary"]["overall_confidence"] is None


def test_synthesis_banner_reflects_unverified_and_never_defaults_88(fake_bus, mock_groq):
    agent = AsyncSynthesisAgent("synthesis_agent", fake_bus, {})

    banner_none = agent._build_consensus_banner({
        "consensus": {"status": "UNVERIFIED", "notes": "No claims verified."},
        "summary": {"overall_confidence": None, "entailed_claims": 0, "total_claims": 0},
    })
    assert "unverified" in banner_none.lower()
    assert "88%" not in banner_none
    assert "85%" not in banner_none

    banner_empty = agent._build_consensus_banner({})
    assert "unverified" in banner_empty.lower()
    assert "88%" not in banner_empty
