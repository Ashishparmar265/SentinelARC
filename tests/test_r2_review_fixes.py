"""Second external review: WAL, PDF SSRF, grounding 'unchecked' label, dispatch rollback, startup health."""

import sqlite3
from contextlib import closing

import pytest
import responses
from fastapi.testclient import TestClient

import async_main
import src.database as db_mod
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import (
    MAX_NLI_CHECKS_PER_REPORT,
    AsyncFactCheckerAgent,
    build_grounding_banner,
)
from src.database import SessionLocal, Workflow
from src.protocols.acp_schema import ACPMsgType
from tests.conftest import make_sample_pdf_bytes

# --- SQLite WAL -------------------------------------------------------------------------------------------


def test_engine_puts_shared_sqlite_file_in_wal_mode_with_busy_timeout(temp_db):
    with db_mod.engine.connect() as conn:
        mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
        timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
    assert str(mode).lower() == "wal"
    assert int(timeout) >= 5000

    # WAL is persisted in the file, so raw sqlite3 connections used by the agents see it too.
    with closing(sqlite3.connect(str(temp_db))) as raw:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


# --- SSRF on PDF downloads ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pdf_url",
    ["http://127.0.0.1/paper.pdf", "http://169.254.169.254/latest/meta-data", "http://localhost/x.pdf", "file:///etc/passwd"],
)
def test_pdf_download_refuses_internal_urls_without_requesting_them(fake_bus, pdf_url):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        assert agent._download_pdf_bytes_sync(pdf_url, 5 * 1024 * 1024) is None
        assert len(rsps.calls) == 0


def test_pdf_download_revalidates_every_redirect_hop(fake_bus):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(
            responses.GET,
            "https://papers.example.org/open.pdf",
            status=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/iam"},
        )
        assert agent._download_pdf_bytes_sync("https://papers.example.org/open.pdf", 5 * 1024 * 1024) is None
        assert [c.request.url for c in rsps.calls] == ["https://papers.example.org/open.pdf"]


def test_pdf_download_follows_public_redirect(fake_bus):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    pdf = make_sample_pdf_bytes("Redirected open-access PDF content. " * 20)
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, "https://doi.example.org/10.1/x", status=301,
                 headers={"Location": "https://cdn.example.org/x.pdf"})
        rsps.add(responses.GET, "https://cdn.example.org/x.pdf", body=pdf, status=200,
                 content_type="application/pdf")
        assert agent._download_pdf_bytes_sync("https://doi.example.org/10.1/x", 5 * 1024 * 1024) == pdf


# --- Grounding: cited-but-unchecked is not "unsupported" ------------------------------------------------------


async def test_citations_beyond_nli_budget_are_unchecked_not_unsupported(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    n_cited = MAX_NLI_CHECKS_PER_REPORT + 3
    mock_groq.queue_responses([
        "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.9\nNUMERICAL_MATCH: True\n"
        "GROUNDING_QUOTE: ok\nREASONING: ok."
    ] * MAX_NLI_CHECKS_PER_REPORT)
    lines = [f"Finding number {i} holds on benchmark suite {i} [Src](https://example.org/src)." for i in range(n_cited)]
    report = "# Research Synthesis: Budget\n\n## 1. Summary\n" + "\n".join(lines) + "\n"
    sources = [{"title": "Src", "url": "https://example.org/src",
                "content": " ".join(f"Finding number {i} holds on benchmark suite {i}." for i in range(n_cited))}]

    await agent._perform_grounding_check({"task_id": "t_budget", "report_content": report, "sources": sources})

    data = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT][0].payload["data"]
    summary = data["summary"]
    assert summary["checked_claims"] == MAX_NLI_CHECKS_PER_REPORT
    assert summary["unchecked_claims"] == 3
    assert summary["unsupported_claims"] == 0
    assert summary["grounding_status"] != "GROUNDED"  # not every citation was looked at
    assert "3 cited but unchecked" in data["grounded_report"]


def test_banner_reports_unchecked_separately():
    banner = build_grounding_banner({
        "summary": {"overall_confidence": 0.9, "supported_claims": 2, "unsupported_claims": 1,
                    "contradicted_claims": 0, "neutral_claims": 0, "unchecked_claims": 4,
                    "checked_claims": 2, "total_claims": 7, "grounding_status": "PARTIALLY GROUNDED"},
        "claims_processed": [],
    })
    assert "1 uncited" in banner
    assert "4 cited but unchecked" in banner
    assert "2/7 claims checked" in banner


# --- API: dispatch failure rollback and startup health --------------------------------------------------------


class _BrokenBus:
    is_connected = True

    async def publish_message(self, message):
        raise ConnectionError("channel closed")


def test_failed_publish_removes_workflow_row_so_user_is_not_locked_out(monkeypatch, temp_db):
    monkeypatch.setenv("INTERNAL_API_KEY", "k-r2")
    monkeypatch.setitem(async_main.state, "orchestrator", None)
    monkeypatch.setitem(async_main.state, "message_bus", _BrokenBus())
    monkeypatch.setitem(async_main.state, "initialized", True)
    client = TestClient(async_main.app)
    headers = {"X-Internal-Key": "k-r2"}

    r = client.post("/research", json={"query": "q", "user_id": 7, "task_id": "t_r2_fail"}, headers=headers)
    assert r.status_code == 503

    db = SessionLocal()
    try:
        assert db.query(Workflow).filter_by(task_id="t_r2_fail").first() is None
    finally:
        db.close()

    # The limit check no longer sees a phantom in-progress workflow for this user.
    assert async_main.check_workflow_limits(7) is None


def test_health_returns_503_with_reason_until_initialized(monkeypatch):
    monkeypatch.setitem(async_main.state, "initialized", False)
    monkeypatch.setitem(async_main.state, "orchestrator", None)
    monkeypatch.setitem(async_main.state, "message_bus", None)
    monkeypatch.setitem(async_main.state, "init_error", "RabbitMQ connection failed")
    r = TestClient(async_main.app).get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "initializing"
    assert r.json()["init_error"] == "RabbitMQ connection failed"


async def test_initialization_retries_until_broker_is_reachable(monkeypatch):
    monkeypatch.setitem(async_main.state, "initialized", False)
    monkeypatch.setitem(async_main.state, "init_error", None)
    attempts = []

    async def _flaky_init():
        attempts.append(1)
        if len(attempts) < 3:
            async_main.state["init_error"] = "connection refused"
        else:
            async_main.state["initialized"] = True

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(async_main, "initialize_system", _flaky_init)
    monkeypatch.setattr(async_main.asyncio, "sleep", _no_sleep)
    await async_main.initialize_system_with_retry()
    assert len(attempts) == 3
    assert async_main.state["initialized"] is True


# --- Concurrent boot: nine processes run init_db() against one fresh file --------------------------------


def test_concurrent_init_db_across_processes_does_not_race(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    db_file = tmp_path / "boot_race.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_file}", "PYTHONPATH": str(root)}
    code = "import src.database as d; d.init_db(); print('ok')"
    procs = [
        subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for _ in range(8)
    ]
    outputs = [p.communicate(timeout=60)[0] for p in procs]

    for p, out in zip(procs, outputs, strict=True):
        assert p.returncode == 0, out
        assert "already exists" not in out and "locked" not in out, out
    with closing(sqlite3.connect(str(db_file))) as conn:
        migrations = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
    assert "s4_purge_plaintext_sessions_v1" in migrations


# --- Live-run findings: grounding needs claim-relevant evidence and clickable citations -----------------------


def test_premise_selection_finds_relevant_passage_deep_in_full_text():
    filler = "Contents 1 Introduction 2 Background 3 Related Work. " * 200
    key = "Our retrieval reranker cuts hallucination rate from 18.2% to 6.1% on TruthfulQA."
    source = {"title": "T", "url": "https://x.org", "content": filler + key + " " + filler,
              "abstract": "A short abstract."}
    premise = AsyncFactCheckerAgent._get_source_premise_text(
        source, "The reranker reduced hallucination rate to 6.1% on TruthfulQA [T](https://x.org)."
    )
    assert "6.1%" in premise
    assert len(premise) <= 1500


def test_premise_falls_back_to_abstract_when_nothing_matches():
    source = {"content": "zzz " * 2000, "abstract": "Abstract about graphs."}
    assert AsyncFactCheckerAgent._get_source_premise_text(source, "Quantum chemistry results.") == (
        "Abstract about graphs."
    )


def test_source_number_references_become_clickable_citations():
    from src.agents.async_synthesis_agent import link_source_references

    sources = [{"title": "Alpha Paper", "url": "https://a.org/x"}, {"title": "Beta", "url": "https://b.org/y"}]
    assert link_source_references("Source 1 proposes a taxonomy.", sources) == (
        "[Alpha Paper](https://a.org/x) proposes a taxonomy."
    )
    assert link_source_references("Sources 1 and 2 agree.", sources) == (
        "[Alpha Paper](https://a.org/x); [Beta](https://b.org/y) agree."
    )
    assert link_source_references("prior work [2].", sources) == "prior work [Beta](https://b.org/y)."
    # Untouched: existing links, unknown numbers, ordinary words.
    assert link_source_references("see [Alpha](https://a.org/x) and Source 9.", sources) == (
        "see [Alpha](https://a.org/x) and Source 9."
    )
    assert link_source_references("Open Source 2 models", sources) == "Open Source 2 models"


async def test_every_delivered_message_increments_task_counter(fake_bus):
    from src.agents.async_base_agent import TASKS_PROCESSED
    from src.agents.async_search_agent import AsyncSearchAgent
    from src.protocols.acp_schema import ACPMessage, StatusUpdatePayload

    agent = AsyncSearchAgent("search_agent", fake_bus, {})
    await agent.start()
    counter = TASKS_PROCESSED.labels(agent_class="AsyncSearchAgent", task_type=ACPMsgType.STATUS_UPDATE.value)
    before = counter._value.get()
    try:
        await fake_bus.publish_message(ACPMessage(
            sender_id="orchestrator", receiver_id="search_agent", msg_type=ACPMsgType.STATUS_UPDATE,
            payload=StatusUpdatePayload(status="noop", progress=0.0).model_dump(),
        ))
        await fake_bus.drain()
    finally:
        await agent.stop()
    assert counter._value.get() == before + 1
