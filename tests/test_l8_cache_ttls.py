"""Tests for L8: TTL enforcement and exclusion of empty/degraded/fallback entries across all 4 caches."""

import re
import sqlite3

import responses
from freezegun import freeze_time

from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent


def test_search_cache_ttl_and_rejects_empty(fake_bus, temp_db, monkeypatch):
    monkeypatch.setenv("SEARCH_CACHE_TTL_HOURS", "2")
    agent = AsyncSearchAgent("search_agent", fake_bus, {})

    with freeze_time("2026-06-01 00:00:00") as frozen:
        # Empty results must not be cached
        agent._save_cache("empty query", [])
        assert agent._check_cache("empty query") is None

        # Non-empty results cached and hit within TTL
        papers = [{"title": "Paper 1", "url": "https://example.org/1"}]
        agent._save_cache("valid query", papers)
        assert agent._check_cache("valid query") == papers

        # Past TTL -> cache miss
        frozen.move_to("2026-06-01 02:01:00")
        assert agent._check_cache("valid query") is None


async def test_search_does_not_cache_degraded_upstream_failure(fake_bus, mock_groq, temp_db):
    agent = AsyncSearchAgent("search_agent", fake_bus, {})
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        # OpenAlex returns 500 (degraded), arXiv returns 1 paper
        rsps.add(responses.GET, re.compile(r"https://api\.openalex\.org/.*"), status=500)
        rsps.add(responses.GET, re.compile(r"https://api\.semanticscholar\.org/.*"), json={"data": []}, status=200)
        rsps.add(
            responses.GET,
            re.compile(r"https?://export\.arxiv\.org/.*"),
            body="""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Partial Paper</title><summary>Abs</summary><id>http://arxiv.org/abs/1</id><published>2025-01-01T00:00:00Z</published></entry></feed>""",
            status=200,
        )
        rsps.add(
            responses.GET,
            re.compile(r"https://eutils\.ncbi\.nlm\.nih\.gov/.*"),
            json={"esearchresult": {"idlist": []}},
            status=200,
        )

        await agent._perform_multi_source_search({"query": "degraded query", "task_id": "t_deg"})

    assert agent._check_cache("degraded query") is None


def test_document_cache_ttl_and_rejects_fallback(fake_bus, temp_db, monkeypatch):
    monkeypatch.setenv("DOC_CACHE_TTL_HOURS", "4")
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})

    with freeze_time("2026-06-01 00:00:00") as frozen:
        # Fallback / unsuccessful docs must NOT be cached
        agent._save_doc_cache("k_fb", {
            "url": "https://example.org/p",
            "title": "Fallback",
            "content": "Paper Title: Fallback. Full content gated.",
            "word_count": 6,
            "extraction_successful": False,
            "used_fallback": True,
            "method": "abstract_fallback",
        })
        assert agent._check_doc_cache("k_fb") is None

        # Valid extracted doc cached within TTL, expired after TTL
        agent._save_doc_cache("k_ok", {
            "url": "https://example.org/ok.pdf",
            "title": "Valid Paper",
            "content": "Full paper text extracted cleanly.",
            "word_count": 5,
            "extraction_successful": True,
            "used_fallback": False,
            "method": "native_pdf",
        })
        assert agent._check_doc_cache("k_ok") is not None

        frozen.move_to("2026-06-01 04:01:00")
        assert agent._check_doc_cache("k_ok") is None


async def test_fact_cache_ttl_and_skips_heuristic_fallback(fake_bus, temp_db, monkeypatch):
    monkeypatch.setenv("FACT_CACHE_TTL_HOURS", "3")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})

    # Heuristic fallback without GROQ_API_KEY must NOT pollute fact_check_cache
    await agent._validate_nli_async("Premise text.", "Hypothesis text.")
    conn = sqlite3.connect(str(temp_db))
    cnt = conn.execute("SELECT COUNT(*) FROM fact_check_cache").fetchone()[0]
    conn.close()
    assert cnt == 0

    with freeze_time("2026-06-01 00:00:00") as frozen:
        agent._save_fact_cache("h1", "claim", "premise", {
            "nli_verdict": "ENTAILMENT",
            "nli_confidence": 0.9,
            "numerical_match": True,
            "grounding_quote": "premise",
            "reasoning": "verified",
        })
        assert agent._check_fact_cache("h1") is not None

        frozen.move_to("2026-06-01 03:01:00")
        assert agent._check_fact_cache("h1") is None


async def test_synthesis_cache_ttl_and_rejects_fallback_or_error(fake_bus, mock_groq, temp_db, monkeypatch):
    monkeypatch.setenv("SYNTHESIS_CACHE_TTL_HOURS", "6")
    agent = AsyncSynthesisAgent("synthesis_agent", fake_bus, {})

    with freeze_time("2026-06-01 00:00:00") as frozen:
        # Empty and fallback/error reports must NOT be saved
        agent._save_synthesis_cache("h_empty", "q", "", 0, 0)
        assert agent._check_synthesis_cache("h_empty") is None

        agent._save_synthesis_cache(
            "h_fb",
            "q",
            "# Research Synthesis: q\n\n> ⚠️ **Notice:** LLM synthesis endpoints temporarily reached capacity.",
            12,
            1,
            is_fallback=True,
        )
        assert agent._check_synthesis_cache("h_fb") is None

        # Also when LLM fails during _synthesize_research_report, fallback report is NOT cached
        mock_groq.set_error(RuntimeError("Groq down"))
        await agent._synthesize_research_report({
            "query": "llm outage topic",
            "search_results": [{"title": "Paper", "url": "https://example.org/p", "abstract": "Good abstract"}],
            "extracted_content": [{"title": "Paper", "url": "https://example.org/p", "content": "Good content"}],
            "fact_check_results": {},
            "task_id": "t_l8_synth",
        })
        conn = sqlite3.connect(str(temp_db))
        cnt = conn.execute("SELECT COUNT(*) FROM synthesis_cache").fetchone()[0]
        conn.close()
        assert cnt == 0

        # Valid report is cached and expires after TTL
        agent._save_synthesis_cache("h_ok", "q", "# Valid Synthesis\n\n## 1. Summary\nBody", 6, 1)
        assert agent._check_synthesis_cache("h_ok") is not None

        frozen.move_to("2026-06-01 06:01:00")
        assert agent._check_synthesis_cache("h_ok") is None
