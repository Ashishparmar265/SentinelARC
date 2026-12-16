"""Tests for C3: post-synthesis Report Grounding Check."""

from src.agents.async_fact_checker_agent import (
    AsyncFactCheckerAgent,
    build_grounding_banner,
    extract_report_claims,
)
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMsgType
from tests.conftest import FakeMessageBus


def test_extract_report_claims_separates_cited_and_uncited_and_skips_boilerplate():
    report = (
        "# Research Synthesis: Neural Scaling\n\n"
        "> [!NOTE]\n"
        "> ### 🛡️ Report Grounding Check\n"
        "> - **Grounding Status:** ⚪ **UNVERIFIED**\n\n"
        "| # | Paper |\n|---|---|\n| 1 | Foo |\n\n"
        "## 1. 📌 Executive Summary & Key Takeaways\n"
        "Scaling laws predict cross-entropy loss smoothly over compute budgets [Scaling Laws](https://example.org/scaling).\n"
        "Uncited claims without a citation link must be flagged as unsupported.\n"
        "A second cited study reports 94.5% accuracy on held-out tasks [Alpha Paper](https://example.org/alpha).\n"
    )
    claims = extract_report_claims(report)
    assert len(claims) == 3
    assert claims[0]["has_citation"] is True
    assert claims[0]["citations"] == [("Scaling Laws", "https://example.org/scaling")]
    assert claims[1]["has_citation"] is False
    assert claims[2]["has_citation"] is True
    assert claims[2]["citations"] == [("Alpha Paper", "https://example.org/alpha")]


async def test_grounding_check_verifies_each_claim_against_its_own_cited_source(fake_bus, mock_groq, mock_http):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    mock_groq.queue_responses([
        (
            "NLI_VERDICT: ENTAILMENT\n"
            "NLI_CONFIDENCE: 0.94\n"
            "NUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: Alpha achieves 91% accuracy.\n"
            "REASONING: Directly stated in Alpha source."
        ),
        (
            "NLI_VERDICT: CONTRADICTION\n"
            "NLI_CONFIDENCE: 0.85\n"
            "NUMERICAL_MATCH: False\n"
            "GROUNDING_QUOTE: Beta degrades accuracy to 40%.\n"
            "REASONING: Report contradicts Beta source."
        ),
    ])

    report = (
        "# Research Synthesis: Alpha vs Beta\n\n"
        "## 1. Summary\n"
        "Alpha achieves 91% accuracy on ImageNet [Alpha](https://example.org/alpha).\n"
        "Beta improves accuracy to 99% on ImageNet [Beta](https://example.org/beta).\n"
        "Every model converges instantly without tuning.\n"
    )
    sources = [
        {"title": "Alpha", "url": "https://example.org/alpha", "content": "Alpha achieves 91% accuracy on ImageNet."},
        {"title": "Beta", "url": "https://example.org/beta", "content": "Beta degrades accuracy to 40% on ImageNet."},
    ]

    await agent._perform_grounding_check({
        "task_id": "t_c3_check",
        "report_content": report,
        "sources": sources,
    })

    # Verify each prompt ONLY contained the text of the source cited by that sentence
    seen_prompts = [c["messages"][1]["content"] for c in mock_groq.calls]
    assert len(seen_prompts) == 2
    alpha_prompt = [p for p in seen_prompts if "Alpha achieves 91% accuracy" in p][0]
    beta_prompt = [p for p in seen_prompts if "Beta improves accuracy" in p][0]
    assert "Alpha achieves 91% accuracy on ImageNet." in alpha_prompt
    assert "Beta degrades" not in alpha_prompt
    assert "Beta degrades accuracy to 40%" in beta_prompt
    assert "Alpha achieves" not in beta_prompt

    submit_msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(submit_msgs) == 1
    data = submit_msgs[0].payload["data"]
    summary = data["summary"]
    assert summary["supported_claims"] == 1
    assert summary["contradicted_claims"] == 1
    assert summary["unsupported_claims"] == 1
    assert summary["checked_claims"] == 2
    assert summary["total_claims"] == 3
    assert summary["overall_confidence"] is not None
    assert "consensus" not in data

    banner = data["grounded_report"]
    assert "Report Grounding Check" in banner
    assert "1 supported" in banner
    assert "1 unsupported" in banner
    assert "1 contradicted" in banner
    assert "cross-document consensus" not in banner.lower()


async def test_grounding_check_confidence_none_when_only_uncited_claims(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    report = (
        "# Research Synthesis: Uncited\n\n"
        "## 1. Summary\n"
        "This first claim sentence has no citation link at all.\n"
        "This second claim sentence also lacks any inline citation.\n"
    )
    await agent._perform_grounding_check({
        "task_id": "t_c3_uncited",
        "report_content": report,
        "sources": [{"title": "Unused", "url": "https://example.org/unused", "content": "Some text."}],
    })

    data = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT][0].payload["data"]
    summary = data["summary"]
    assert summary["supported_claims"] == 0
    assert summary["unsupported_claims"] == 2
    assert summary["contradicted_claims"] == 0
    assert summary["checked_claims"] == 0
    assert summary["overall_confidence"] is None
    assert summary["grounding_status"] == "UNVERIFIED"
    assert "**Grounding Confidence:** **Unverified**" in data["grounded_report"]


async def test_orchestrator_runs_synthesis_before_grounding_check(fake_bus, temp_db):
    bus = FakeMessageBus(auto_dispatch=False)
    orch = AsyncOrchestratorAgent("orchestrator", bus, {})
    await orch.start_research("attention scaling", user_id=1, task_id="t_c3_order")

    from src.protocols.acp_schema import ACPMessage, DataSubmitPayload

    await orch.handle_message(ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="search_results",
            data={"results": [{"title": "Paper", "url": "https://example.org/p", "abstract": "abs"}]},
            task_id="t_c3_order",
        ).model_dump(),
    ))
    assert orch.active_workflows["t_c3_order"]["stage"] == "extraction"

    bus.clear()
    await orch.handle_message(ACPMessage(
        sender_id="extraction_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="extracted_content_batch",
            data={"items": [{"title": "Paper", "url": "https://example.org/p", "content": "Body text."}]},
            task_id="t_c3_order",
        ).model_dump(),
    ))
    assert orch.active_workflows["t_c3_order"]["stage"] == "synthesis"
    assert len(bus.messages_to("synthesis_agent")) == 1
    assert len(bus.messages_to("fact_checker_agent")) == 0

    bus.clear()
    await orch.handle_message(ACPMessage(
        sender_id="synthesis_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="synthesis_report",
            data={"report_content": "# Report\n\nClaim [Paper](https://example.org/p).", "word_count": 5},
            task_id="t_c3_order",
        ).model_dump(),
    ))
    assert orch.active_workflows["t_c3_order"]["stage"] == "grounding_check"
    assert len(bus.messages_to("fact_checker_agent")) == 1
    assert len(bus.messages_to("file_save_agent")) == 0

    bus.clear()
    await orch.handle_message(ACPMessage(
        sender_id="fact_checker_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="grounding_check_results",
            data={
                "summary": {
                    "overall_confidence": 0.9,
                    "supported_claims": 1,
                    "unsupported_claims": 0,
                    "contradicted_claims": 0,
                },
                "grounded_report": "# Report\n\n> [!NOTE]\n> Banner\n\nClaim [Paper](https://example.org/p).",
            },
            task_id="t_c3_order",
        ).model_dump(),
    ))
    assert orch.active_workflows["t_c3_order"]["stage"] == "save"
    assert len(bus.messages_to("file_save_agent")) == 1


def test_build_grounding_banner_has_no_consensus_claim():
    b = build_grounding_banner({
        "summary": {
            "overall_confidence": 0.91,
            "supported_claims": 3,
            "unsupported_claims": 1,
            "contradicted_claims": 0,
            "neutral_claims": 0,
            "checked_claims": 3,
            "total_claims": 4,
            "grounding_status": "PARTIALLY GROUNDED",
        },
        "claims_processed": [],
    })
    assert "Report Grounding Check" in b
    assert "3 supported" in b
    assert "1 unsupported" in b
    assert "0 contradicted" in b
    assert "cross-document consensus" not in b.lower()
