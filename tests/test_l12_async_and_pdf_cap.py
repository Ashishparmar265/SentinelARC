"""Tests for L12: AsyncGroq in search & fact-checker, threaded PyPDF2, and 20 MB PDF cap."""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import responses

from tests.conftest import make_sample_pdf_bytes
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_extraction_agent import AsyncExtractionAgent


def test_no_sync_groq_calls_in_search_or_fact_checker():
    root = Path(__file__).resolve().parent.parent
    search_src = (root / "src" / "agents" / "async_search_agent.py").read_text(encoding="utf-8")
    fc_src = (root / "src" / "agents" / "async_fact_checker_agent.py").read_text(encoding="utf-8")
    assert "from groq import Groq" not in search_src
    assert "from groq import Groq" not in fc_src
    assert "AsyncGroq" in search_src
    assert "AsyncGroq" in fc_src


async def test_search_and_fact_checker_use_async_groq(fake_bus, mock_groq, mock_http):
    search = AsyncSearchAgent("search_agent", fake_bus, {})
    mock_groq.queue_responses([
        "HYDE: Hypothetical abstract about transformers.\nQUERY: transformers",
        "[0]",
    ])
    await search._perform_multi_source_search({"query": "transformers", "task_id": "t_l12_s"})
    assert len(mock_groq.calls) >= 1

    fc = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    mock_groq.set_response(
        "NLI_VERDICT: ENTAILMENT\n"
        "NLI_CONFIDENCE: 0.91\n"
        "NUMERICAL_MATCH: True\n"
        "GROUNDING_QUOTE: Premise supports claim.\n"
        "REASONING: Supported."
    )
    res = await fc._validate_nli_async("Premise supports claim.", "Claim is supported.")
    assert res["nli_verdict"] == "ENTAILMENT"


async def test_pdf_download_rejects_large_content_length(fake_bus):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    too_big = str(20 * 1024 * 1024 + 1)
    valid_pdf = make_sample_pdf_bytes("Valid PDF text over 1000 bytes. " * 20)

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "https://example.org/huge.pdf",
            body=valid_pdf,
            headers={"Content-Length": too_big},
            status=200,
        )
        txt = await agent._fetch_pdf_text_async("https://example.org/huge.pdf")
        assert txt is None


async def test_pdf_download_aborts_streaming_above_20mb_without_content_length(fake_bus, monkeypatch):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    # Keep test fast while verifying real streaming byte-limit abort
    monkeypatch.setattr("src.agents.async_extraction_agent.MAX_PDF_BYTES", 2048)

    valid_pdf = make_sample_pdf_bytes("Streamed PDF payload over threshold. " * 20)
    seen_kwargs = {}

    class _FakeStreamResp:
        status_code = 200
        headers = {}
        content = valid_pdf

        def iter_content(self, chunk_size=65536):
            for _ in range(10):
                yield b"A" * 1024

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def _fake_get(*a, **kw):
        seen_kwargs.update(kw)
        return _FakeStreamResp()

    monkeypatch.setattr("requests.get", _fake_get)
    txt = await agent._fetch_pdf_text_async("https://example.org/streamed_huge.pdf")
    assert txt is None
    assert seen_kwargs.get("stream") is True


async def test_pdf_parsing_runs_in_to_thread_and_succeeds_under_cap(fake_bus, monkeypatch):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    pdf_bytes = make_sample_pdf_bytes("Verified empirical speedup 3.2x across benchmarks. " * 10)

    to_thread_funcs = []
    orig_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, /, *args, **kwargs):
        to_thread_funcs.append(getattr(func, "__name__", str(func)))
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "https://example.org/ok.pdf",
            body=pdf_bytes,
            headers={"Content-Length": str(len(pdf_bytes))},
            content_type="application/pdf",
            status=200,
        )
        txt = await agent._fetch_pdf_text_async("https://example.org/ok.pdf")

    assert txt is not None
    assert "3.2x" in txt
    assert len(to_thread_funcs) >= 1
    assert any("pdf" in name.lower() for name in to_thread_funcs)
