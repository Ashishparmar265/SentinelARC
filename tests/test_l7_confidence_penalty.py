"""Tests for L7: consensus penalty can only lower confidence score (tested at 0.3, 0.6, 0.9)."""

import pytest

from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.protocols.acp_schema import ACPMsgType


@pytest.mark.parametrize(
    "avg_score,expected",
    [
        (0.3, 0.22),
        (0.6, 0.52),
        (0.9, 0.82),
    ],
)
async def test_contested_consensus_penalty_only_lowers_score(avg_score, expected, fake_bus, mock_groq, mock_http, monkeypatch):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})

    # Force a CONTRADICTION so consensus_status == "CONTESTED / SCIENTIFIC DEBATE"
    async def _fake_nli(premise, hypothesis, benchmarks=None):
        return {
            "nli_verdict": "CONTRADICTION",
            "nli_confidence": avg_score,
            "numerical_match": True,
            "grounding_quote": "",
            "reasoning": "Contradicts source.",
        }

    monkeypatch.setattr(agent, "_validate_nli_async", _fake_nli)
    monkeypatch.setattr(agent, "_calculate_epistemic_weight", lambda **kw: (avg_score, {}))

    await agent._perform_fact_check({
        "task_id": f"t_l7_{avg_score}",
        "sources": [{"title": "Paper", "abstract": "Study demonstrates X.", "url": "https://example.org/p"}],
    })

    data_msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(data_msgs) == 1
    summary = data_msgs[0].payload["data"]["summary"]
    assert summary["consensus_status"] == "CONTESTED / SCIENTIFIC DEBATE"
    assert summary["overall_confidence"] == pytest.approx(expected, abs=1e-9)
