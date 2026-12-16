"""Tests for L9: _merge_and_dedupe_papers merges and dedupes search_results by DOI then normalized title."""

from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload


async def test_merge_and_dedupe_search_results_by_doi_and_title(fake_bus):
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start_research("attention mechanisms", user_id=2, task_id="t_l9")

    round1 = [
        {"title": "Paper Alpha", "doi": "https://doi.org/10.1000/ALPHA", "url": "https://example.org/a"},
        {"title": "Study on Attention!", "doi": None, "url": "https://example.org/b"},
    ]
    await orch.handle_message(ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="search_results",
            data={"results": round1},
            task_id="t_l9",
        ).model_dump(),
    ))

    round2 = [
        {"title": "Paper Alpha (Updated Title)", "doi": "10.1000/alpha", "url": "https://example.org/a2"},
        {"title": "  study on   attention ", "doi": "", "url": "https://example.org/b2"},
        {"title": "Paper Gamma", "doi": "10.1000/gamma", "url": "https://example.org/c"},
    ]
    await orch.handle_message(ACPMessage(
        sender_id="search_agent",
        receiver_id="orchestrator",
        msg_type=ACPMsgType.DATA_SUBMIT,
        payload=DataSubmitPayload(
            data_type="search_results",
            data={"results": round2},
            task_id="t_l9",
        ).model_dump(),
    ))

    merged = orch.active_workflows["t_l9"]["search_results"]
    titles = [p["title"] for p in merged]
    assert len(merged) == 3
    assert "Paper Alpha" in titles
    assert "Study on Attention!" in titles
    assert "Paper Gamma" in titles
