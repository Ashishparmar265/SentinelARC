"""Tests for C4: honest feature naming (LLM query expansion, LLM relevance filter, open-access discovery)."""

from pathlib import Path

from src.agents.async_search_agent import AsyncSearchAgent
from src.protocols.acp_schema import ACPMsgType


def test_no_misleading_feature_terms_in_code_or_ui():
    root = Path(__file__).resolve().parent.parent
    files = [
        root / "src" / "agents" / "async_search_agent.py",
        root / "src" / "agents" / "async_extraction_agent.py",
        root / "src" / "agents" / "async_orchestrator.py",
        root / "streamlit_app.py",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8").lower()
        assert "hyde" not in text, f"Found 'hyde' in {path}"
        assert "cross-encoder" not in text, f"Found 'cross-encoder' in {path}"
        assert "cross_encoder" not in text, f"Found 'cross_encoder' in {path}"
        assert "paywall bypass" not in text, f"Found 'paywall bypass' in {path}"
        assert "paywall_bypass" not in text, f"Found 'paywall_bypass' in {path}"


async def test_llm_relevance_filter_preserves_anchors_and_sorts_by_velocity(fake_bus, mock_groq, mock_http):
    agent = AsyncSearchAgent("search_agent", fake_bus, {})
    mock_groq.queue_responses([
        "QUERY: empirical evaluation",
        "[0]",
    ])
    await agent._perform_multi_source_search({"query": "empirical evaluation", "task_id": "t_c4"})
    msgs = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT]
    assert len(msgs) == 1
    results = msgs[0].payload["data"]["results"]
    assert len(results) >= 1
    # Final order is descending by (is_anchor, citation_velocity)
    keys = [(r["is_anchor"], r["citation_velocity"]) for r in results]
    assert keys == sorted(keys, reverse=True)
