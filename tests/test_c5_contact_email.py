"""Tests for C5: CONTACT_EMAIL replaces hardcoded deepmind.edu identity."""

from pathlib import Path

import responses

from src.agents.async_base_agent import get_contact_email, get_scholarly_user_agent
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_search_agent import AsyncSearchAgent


def test_user_agent_reflects_contact_email(monkeypatch):
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)
    assert get_contact_email() == ""
    assert get_scholarly_user_agent() == "SentinelARC/2.0 (+https://github.com/Ashishparmar265/SentinelARC)"

    monkeypatch.setenv("CONTACT_EMAIL", "owner@example.org")
    assert get_contact_email() == "owner@example.org"
    assert (
        get_scholarly_user_agent()
        == "SentinelARC/2.0 (+https://github.com/Ashishparmar265/SentinelARC; mailto:owner@example.org)"
    )


async def test_unpaywall_skipped_when_contact_email_unset_and_used_when_set(fake_bus, monkeypatch):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})

    monkeypatch.delenv("CONTACT_EMAIL", raising=False)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        # No Unpaywall route added; calling requests.get would raise ConnectionError if not skipped
        res = await agent._fetch_unpaywall_open_access_pdf("10.1000/test.doi.1")
        assert res is None
        assert len(rsps.calls) == 0

    monkeypatch.setenv("CONTACT_EMAIL", "contact@example.org")
    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "https://api.unpaywall.org/v2/10.1000/test.doi.1",
            json={"is_oa": True, "best_oa_location": {"url_for_pdf": "https://example.org/oa.pdf"}},
            status=200,
        )
        res = await agent._fetch_unpaywall_open_access_pdf("10.1000/test.doi.1")
        assert res == "https://example.org/oa.pdf"
        assert "email=contact%40example.org" in rsps.calls[0].request.url
        assert "mailto:contact@example.org" in rsps.calls[0].request.headers["User-Agent"]


async def test_search_and_grounding_send_dynamic_user_agent(fake_bus, monkeypatch):
    search = AsyncSearchAgent("search_agent", fake_bus, {})
    fc = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})

    monkeypatch.setenv("CONTACT_EMAIL", "")
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, "https://api.openalex.org/works", json={"results": []}, status=200)
        rsps.add(responses.GET, "https://api.crossref.org/works/10.1000/xyz", json={"message": {}}, status=200)
        await search._fetch_openalex_async("transformers")
        await fc._verify_doi_crossref_async("10.1000/xyz")
        assert rsps.calls[0].request.headers["User-Agent"] == "SentinelARC/2.0 (+https://github.com/Ashishparmar265/SentinelARC)"
        assert rsps.calls[1].request.headers["User-Agent"] == "SentinelARC/2.0 (+https://github.com/Ashishparmar265/SentinelARC)"


def test_no_deepmind_email_in_code_or_env_example():
    root = Path(__file__).resolve().parent.parent
    assert "CONTACT_EMAIL=" in (root / ".env.example").read_text(encoding="utf-8")
    for p in list((root / "src").rglob("*.py")) + [root / "async_main.py", root / "streamlit_app.py"]:
        assert "deepmind.edu" not in p.read_text(encoding="utf-8").lower()
