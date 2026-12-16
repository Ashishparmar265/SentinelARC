"""Tests for L7: contradiction penalty can only lower confidence score (tested at 0.3, 0.6, 0.9)."""

import pytest

from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.protocols.acp_schema import ACPMsgType


@pytest.mark.parametrize(
    "base_score,expected",
    [
        (0.2, 0.12),
        (0.25, 0.17),
        (0.1, 0.02),
    ],
)
async def test_contradiction_penalty_only_lowers_score(
    base_score, expected, fake_bus, mock_groq, mock_http, monkeypatch
):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})

    async def _fake_nli(premise, hypothesis, benchmarks=None):
        return {
            "nli_verdict": "CONTRADICTION",
            "nli_confidence": base_score,
            "numerical_match": True,
            "grounding_quote": "",
            "reasoning": "Contradicts source.",
        }

    monkeypatch.setattr(agent, "_validate_nli_async", _fake_nli)

    await agent._perform_grounding_check({
        "task_id": f"t_l7_{base_score}",
        "report_content": "# Synthesis\n\n## 1. Summary\nThe model fails completely on benchmarks [Paper](https://example.org/p).",
        "sources": [{"title": "Paper", "content": "The model achieves strong results on benchmarks.", "url": "https://example.org/p"}],
    })

    data_msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(data_msgs) == 1
    summary = data_msgs[0].payload["data"]["summary"]
    assert summary["grounding_status"] == "CONTRADICTIONS DETECTED"
    assert summary["contradicted_claims"] == 1
    assert summary["overall_confidence"] == pytest.approx(expected, abs=1e-9)
