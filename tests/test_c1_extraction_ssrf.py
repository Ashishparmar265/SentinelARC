"""Tests for C1: real httpx+trafilatura extraction, SSRF guard, fallback order, and mock-cache purge migration."""

import logging
import socket
import sqlite3

import httpx
import pytest
import responses
import respx
from sqlalchemy import create_engine, text

import src.database as db_mod
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.web_fetch import SSRFBlockedError, fetch_readable_web_text, validate_public_url
from tests.conftest import make_sample_pdf_bytes


def _mock_public_dns(monkeypatch, mapping=None):
    """Mock socket.getaddrinfo without external network calls."""
    mapping = mapping or {}

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        ip = mapping.get(host, "93.184.216.34")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/secret",
        "http://10.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/admin",
        "http://localhost:8080/health",
        "http://[::1]/secret",
        "http://[::ffff:127.0.0.1]/secret",
        "ftp://public-paper.test/file.txt",
        "file:///etc/passwd",
    ],
)
def test_ssrf_guard_blocks_disallowed_targets_and_schemes(blocked_url, monkeypatch):
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "localhost":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 80))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(SSRFBlockedError):
        validate_public_url(blocked_url)


def test_ssrf_guard_blocks_hostname_resolving_to_private_ip(monkeypatch):
    _mock_public_dns(monkeypatch, {"rebind.test": "10.20.30.40"})
    with pytest.raises(SSRFBlockedError):
        validate_public_url("https://rebind.test/paper.html")


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://127.0.0.1/internal",
        "http://10.10.0.5/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8000/admin",
    ],
)
async def test_ssrf_guard_blocks_redirects_to_private_or_metadata_ips(redirect_target, monkeypatch):
    _mock_public_dns(monkeypatch, {"public-paper.test": "93.184.216.34", "localhost": "127.0.0.1"})

    with respx.mock(assert_all_mocked=True) as rsps:
        rsps.get("https://public-paper.test/article").mock(
            return_value=httpx.Response(302, headers={"Location": redirect_target})
        )
        # Crucially, no route is registered for redirect_target; if fetched it would raise.
        result = await fetch_readable_web_text("https://public-paper.test/article")
        assert result is None


async def test_web_fetch_enforces_max_3_redirects_and_5mb_cap(monkeypatch):
    _mock_public_dns(monkeypatch)

    with respx.mock(assert_all_mocked=True) as rsps:
        rsps.get("https://public-paper.test/r0").mock(return_value=httpx.Response(302, headers={"Location": "https://public-paper.test/r1"}))
        rsps.get("https://public-paper.test/r1").mock(return_value=httpx.Response(302, headers={"Location": "https://public-paper.test/r2"}))
        rsps.get("https://public-paper.test/r2").mock(return_value=httpx.Response(302, headers={"Location": "https://public-paper.test/r3"}))
        rsps.get("https://public-paper.test/r3").mock(return_value=httpx.Response(302, headers={"Location": "https://public-paper.test/r4"}))
        # 4th redirect must abort without requesting r4
        assert await fetch_readable_web_text("https://public-paper.test/r0") is None

    with respx.mock(assert_all_mocked=True) as rsps:
        oversized = b"<html><body><p>" + (b"x" * 2048) + b"</p></body></html>"
        rsps.get("https://public-paper.test/big").mock(
            return_value=httpx.Response(200, content=oversized, headers={"Content-Type": "text/html"})
        )
        assert await fetch_readable_web_text("https://public-paper.test/big", max_bytes=1024) is None


async def test_extractor_never_returns_placeholder_and_uses_real_trafilatura(fake_bus, monkeypatch):
    _mock_public_dns(monkeypatch)
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})

    html_body = (
        "<html><body><article><h1>Real Paper Study</h1><p>"
        + ("Empirical evaluation across three benchmarks demonstrates 94.2% accuracy with low latency. " * 4)
        + "</p></article></body></html>"
    )

    with respx.mock(assert_all_mocked=True) as rsps:
        rsps.get("https://public-paper.test/study").mock(
            return_value=httpx.Response(200, text=html_body, headers={"Content-Type": "text/html"})
        )
        doc = await agent._extract_single_candidate(
            {
                "url": "https://public-paper.test/study",
                "title": "Real Paper Study",
                "abstract": "Fallback abstract text that is long enough to be valid.",
                "source": "Web",
            },
            task_id="t_c1_real",
        )

    assert doc["method"] == "web_fetch"
    assert "This is extracted content from" not in doc["content"]
    assert "94.2% accuracy" in doc["content"]


async def test_fallback_order_web_to_core_to_abstract(fake_bus, monkeypatch):
    _mock_public_dns(monkeypatch)
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})

    # 1. Web fetch blocked by SSRF -> falls through to CORE -> succeeds
    pdf_bytes = make_sample_pdf_bytes("CORE open-access paper full text achieves 91.5% F1 score. " * 10)
    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "https://api.core.ac.uk/v3/search/works",
            json={"results": [{"downloadUrl": "https://public-core.test/paper.pdf"}]},
            status=200,
        )
        rsps.add(
            responses.GET,
            "https://public-core.test/paper.pdf",
            body=pdf_bytes,
            headers={"Content-Length": str(len(pdf_bytes))},
            status=200,
        )
        doc_core = await agent._extract_single_candidate(
            {
                "url": "http://169.254.169.254/latest/meta-data/",
                "title": "SSRF Blocked Paper",
                "abstract": "Abstract fallback text for SSRF paper with enough length.",
                "source": "Web",
            },
            task_id="t_c1_core",
        )

    assert doc_core["method"] == "core_oa_discovery"
    assert "91.5% F1 score" in doc_core["content"]
    assert "This is extracted content from" not in doc_core["content"]

    # 2. Both web fetch (HTTP 500) and CORE (HTTP 500) fail -> falls through to abstract
    with respx.mock(assert_all_mocked=True) as rx, responses.RequestsMock() as rsps:
        rx.get("https://public-paper.test/broken").mock(return_value=httpx.Response(500))
        rsps.add(responses.GET, "https://api.core.ac.uk/v3/search/works", status=500)

        doc_abs = await agent._extract_single_candidate(
            {
                "url": "https://public-paper.test/broken",
                "title": "Broken Paper",
                "abstract": "Genuine paper abstract preserved as final fallback when full text fails.",
                "source": "OpenAlex",
            },
            task_id="t_c1_abs",
        )

    assert doc_abs["method"] == "abstract_fallback"
    assert doc_abs["used_fallback"] is True
    assert "Genuine paper abstract" in doc_abs["content"]
    assert "This is extracted content from" not in doc_abs["content"]


def test_migration_purges_mock_document_cache_rows_and_logs(tmp_path, monkeypatch, caplog):
    db_file = tmp_path / "c1_mig.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            """
            CREATE TABLE document_cache (
                doc_hash TEXT PRIMARY KEY,
                url TEXT,
                title TEXT,
                content TEXT,
                word_count INTEGER,
                sections_json TEXT,
                benchmarks_json TEXT,
                method TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO document_cache (doc_hash, url, title, content, word_count, method) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "h1",
                "https://example.com/1",
                "Fake 1",
                "This is extracted content from https://example.com/1. Placeholder.",
                10,
                "mcp_browse",
            ),
        )
        conn.execute(
            "INSERT INTO document_cache (doc_hash, url, title, content, word_count, method) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "h2",
                "https://example.com/2",
                "Fake 2",
                "Prefix This is extracted content from https://example.com/2.",
                10,
                "mcp_browse",
            ),
        )
        conn.execute(
            "INSERT INTO document_cache (doc_hash, url, title, content, word_count, method) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "h3",
                "https://arxiv.org/pdf/2401.00001.pdf",
                "Real",
                "Genuine full-text scientific paper content.",
                6,
                "native_pdf",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    db_url = f"sqlite:///{db_file}"
    new_engine = create_engine(db_url, connect_args={"check_same_thread": False})
    orig_engine = db_mod.engine
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(db_mod, "DATABASE_URL", db_url)
    monkeypatch.setattr(db_mod, "engine", new_engine)
    db_mod.SessionLocal.configure(bind=new_engine)

    try:
        with caplog.at_level(logging.INFO, logger="src.database"):
            db_mod.init_db()

        with new_engine.connect() as c:
            rows = c.execute(text("SELECT doc_hash FROM document_cache")).fetchall()
            assert [r[0] for r in rows] == ["h3"]
            migs = c.execute(
                text("SELECT name FROM schema_migrations WHERE name = 'c1_purge_mock_document_cache_v1'")
            ).fetchall()
            assert len(migs) == 1

        assert any("removed 2 mock document_cache row(s)" in rec.message for rec in caplog.records)
    finally:
        db_mod.SessionLocal.configure(bind=orig_engine)
        new_engine.dispose()
