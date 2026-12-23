"""Third review (R3) regression tests for items A1–A8."""

import importlib.util
import stat
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import responses

import streamlit_app
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import (
    AsyncFactCheckerAgent,
    build_grounding_banner,
)
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent
from src.protocols.acp_schema import ACPMessage, ACPMsgType, DataSubmitPayload
from src.quality import validate_report_quality

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# A1. Streamlit chat history & New Research Query / report selection
# ---------------------------------------------------------------------------


def _sample_reports():
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    return [
        (1, "Query One", "output/reports/1/r1.md", now),
        (2, "Query Two", "output/reports/1/r2.md", now),
        (3, "Query Three", "output/reports/1/r3.md", now),
    ]


def _report_paths(state: dict) -> list[str]:
    return [item["path"] for item in state["chat_history"] if item.get("type") == "report"]


def test_a1_initial_load_populates_all_reports_once_and_reruns_idempotently():
    state: dict = {}
    reports = _sample_reports()

    changed1 = streamlit_app.sync_chat_history(state, reports)
    assert changed1 is False
    assert state["history_initialized"] is True
    assert _report_paths(state) == [
        "output/reports/1/r1.md",
        "output/reports/1/r2.md",
        "output/reports/1/r3.md",
    ]
    assert len(_report_paths(state)) == len(set(_report_paths(state)))

    changed2 = streamlit_app.sync_chat_history(state, reports)
    assert changed2 is False
    assert len(_report_paths(state)) == 3


def test_a1_new_research_query_stays_empty_and_appends_only_future_reports():
    state: dict = {}
    reports = _sample_reports()
    streamlit_app.sync_chat_history(state, reports)

    streamlit_app.start_new_chat(state, reports)
    assert state["chat_history"] == []
    assert state["shown_reports"] == {r[2] for r in reports}

    # Simulated rerun right after clicking "New Research Query"
    changed = streamlit_app.sync_chat_history(state, reports)
    assert changed is False
    assert state["chat_history"] == []

    # A new report saved AFTER clicking "New Research Query" appears once
    new_rep = (4, "Query Four", "output/reports/1/r4.md", datetime(2026, 12, 17, 12, 5, tzinfo=UTC))
    changed_after = streamlit_app.sync_chat_history(state, [*reports, new_rep])
    assert changed_after is True
    assert _report_paths(state) == ["output/reports/1/r4.md"]

    # Rerun triggered by new_report_found must not duplicate r4
    assert streamlit_app.sync_chat_history(state, [*reports, new_rep]) is False
    assert _report_paths(state) == ["output/reports/1/r4.md"]


def test_a1_selecting_report_shows_only_selected_and_appends_future_once():
    state: dict = {}
    reports = _sample_reports()
    streamlit_app.sync_chat_history(state, reports)

    rep_id, query, fpath, _ = reports[1]
    streamlit_app.select_report_in_chat(state, rep_id, query, fpath, reports)
    assert state["active_report_id"] == rep_id
    assert _report_paths(state) == [fpath]
    assert state["shown_reports"] == {r[2] for r in reports}

    # Rerun keeps only selected report
    assert streamlit_app.sync_chat_history(state, reports) is False
    assert _report_paths(state) == [fpath]

    # Future report appends once without re-adding skipped reports
    new_rep = (4, "Query Four", "output/reports/1/r4.md", datetime(2026, 12, 17, 12, 5, tzinfo=UTC))
    assert streamlit_app.sync_chat_history(state, [*reports, new_rep]) is True
    paths = _report_paths(state)
    assert paths == [fpath, "output/reports/1/r4.md"]
    assert len(paths) == len(set(paths))


# ---------------------------------------------------------------------------
# A2. Grounding status NOT GROUNDED + support_rate
# ---------------------------------------------------------------------------


async def test_a2_all_neutral_claims_set_not_grounded_and_zero_support_rate(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    mock_groq.queue_responses(
        [
            "NLI_VERDICT: NEUTRAL\nNLI_CONFIDENCE: 0.45\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: None\nREASONING: Claim not explicitly entailed.",
            "NLI_VERDICT: NEUTRAL\nNLI_CONFIDENCE: 0.45\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: None\nREASONING: Claim not explicitly entailed.",
        ]
    )

    report = (
        "# Research Synthesis: Neutral Check\n\n"
        "## 1. Summary\n"
        "Model X operates at scale [Src A](https://example.org/a).\n"
        "Model Y scales cleanly [Src B](https://example.org/b).\n"
    )
    sources = [
        {"title": "Src A", "url": "https://example.org/a", "content": "Source A discusses architecture details."},
        {"title": "Src B", "url": "https://example.org/b", "content": "Source B discusses dataset curation."},
    ]

    await agent._perform_grounding_check(
        {"task_id": "t_a2_neutral", "report_content": report, "sources": sources}
    )

    data = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT][0].payload["data"]
    summary = data["summary"]
    assert summary["checked_claims"] == 2
    assert summary["supported_claims"] == 0
    assert summary["contradicted_claims"] == 0
    assert summary["support_rate"] == 0.0
    assert summary["grounding_status"] == "NOT GROUNDED"
    assert summary["overall_confidence"] == pytest.approx(0.45)

    banner = data["grounded_report"]
    assert "NOT GROUNDED" in banner
    assert "0%" in banner
    assert "of checked claims entailed by their cited source" in banner
    assert "mean NLI confidence" in banner


async def test_a2_partial_support_rate_quarter_and_quality_validator_accepts_not_grounded(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    mock_groq.queue_responses(
        [
            "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.90\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: Alpha hits 90%.\nREASONING: Supported.",
            "NLI_VERDICT: NEUTRAL\nNLI_CONFIDENCE: 0.40\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: None\nREASONING: Neutral.",
            "NLI_VERDICT: NEUTRAL\nNLI_CONFIDENCE: 0.40\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: None\nREASONING: Neutral.",
            "NLI_VERDICT: NEUTRAL\nNLI_CONFIDENCE: 0.40\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: None\nREASONING: Neutral.",
        ]
    )

    report = (
        "# Research Synthesis: Quarter Support\n\n"
        "## 1. Summary\n"
        "Claim one hits 90% accuracy on benchmarks [Src](https://example.org/s).\n"
        "Claim two discusses unspecified secondary model hyperparameters [Src](https://example.org/s).\n"
        "Claim three speculates about future deployment costs [Src](https://example.org/s).\n"
        "Claim four compares unrelated baseline assumptions [Src](https://example.org/s).\n"
    )
    sources = [{"title": "Src", "url": "https://example.org/s", "content": "Alpha hits 90% on standard benchmarks."}]

    await agent._perform_grounding_check(
        {"task_id": "t_a2_quarter", "report_content": report, "sources": sources}
    )

    data = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT][0].payload["data"]
    summary = data["summary"]
    assert summary["grounding_status"] == "PARTIALLY GROUNDED"
    assert summary["support_rate"] == 0.25
    assert "25% of checked claims entailed by their cited source" in data["grounded_report"]
    assert "mean NLI confidence" in data["grounded_report"]

    # Also verify banner + quality validator consistency for NOT GROUNDED
    not_grounded_fc = {
        "summary": {
            "overall_confidence": 0.45,
            "supported_claims": 0,
            "unsupported_claims": 0,
            "contradicted_claims": 0,
            "neutral_claims": 2,
            "unchecked_claims": 0,
            "checked_claims": 2,
            "total_claims": 2,
            "support_rate": 0.0,
            "grounding_status": "NOT GROUNDED",
        },
        "claims_processed": [],
    }
    banner_ng = build_grounding_banner(not_grounded_fc)
    assert "🔴 **NOT GROUNDED**" in banner_ng
    full_md = (
        "# Report\n\n"
        + banner_ng
        + "## 1. Summary\nA [Src](https://example.org/s).\n"
        + "## 2. Foundations\nB.\n## 3. Methods\nC.\n## 4. Debates\nD.\n## 5. Future\nE.\n"
    )
    val = validate_report_quality(full_md, sources, not_grounded_fc)
    assert val["valid"] is True, val["errors"]


async def test_a2_unverified_summary_sets_support_rate_none(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    await agent._perform_grounding_check(
        {"task_id": "t_a2_unv", "report_content": "# Report\n\n## 1. Summary\nUncited claim.", "sources": []}
    )
    data = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT][0].payload["data"]
    assert data["summary"]["grounding_status"] == "UNVERIFIED"
    assert data["summary"]["support_rate"] is None


# ---------------------------------------------------------------------------
# A3. Fact-check cache hashes full premise (not first 350 chars)
# ---------------------------------------------------------------------------


async def test_a3_fact_check_cache_key_hashes_full_premise_beyond_350_chars(fake_bus, mock_groq):
    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    prefix = "Shared intro sentence repeated for padding cleanly. " * 8  # > 350 chars
    assert len(prefix) > 350

    premise_a = prefix + " Evidence at tail confirms 98% accuracy."
    premise_b = prefix + " Evidence at tail rejects the hypothesis completely."
    hypothesis = "The proposed method reaches 98% accuracy."

    mock_groq.queue_responses(
        [
            "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.92\nNUMERICAL_MATCH: True\n"
            "GROUNDING_QUOTE: Evidence at tail confirms 98% accuracy.\nREASONING: Tail supports.",
            "NLI_VERDICT: CONTRADICTION\nNLI_CONFIDENCE: 0.88\nNUMERICAL_MATCH: False\n"
            "GROUNDING_QUOTE: Evidence at tail rejects the hypothesis completely.\nREASONING: Tail contradicts.",
        ]
    )

    res_a = await agent._validate_nli_async(premise_a, hypothesis)
    res_b = await agent._validate_nli_async(premise_b, hypothesis)

    assert len(mock_groq.calls) == 2
    assert res_a["nli_verdict"] == "ENTAILMENT"
    assert res_b["nli_verdict"] == "CONTRADICTION"


# ---------------------------------------------------------------------------
# A4. Concurrent, deduplicated Crossref DOI verification with error resilience
# ---------------------------------------------------------------------------


async def test_a4_crossref_doi_checks_run_concurrently_deduped_and_handle_errors(
    fake_bus, mock_groq, monkeypatch
):
    import asyncio

    agent = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    called_dois: list[str] = []

    async def _slow_verify(doi: str) -> bool:
        called_dois.append(doi)
        await asyncio.sleep(0.2)
        if doi == "10.1000/bad":
            raise RuntimeError("Crossref transient error")
        return doi != "10.1000/missing"

    monkeypatch.setattr(agent, "_verify_doi_crossref_async", _slow_verify)

    sources = [
        {"title": "P1", "url": "https://example.org/1", "doi": "10.1000/one", "content": "Text 1."},
        {"title": "P2", "url": "https://example.org/2", "doi": "10.1000/two", "content": "Text 2."},
        {"title": "P2 dup", "url": "https://example.org/2b", "doi": "10.1000/two", "content": "Text 2b."},
        {"title": "P3", "url": "https://example.org/3", "doi": "10.1000/bad", "content": "Text 3."},
        {"title": "P4", "url": "https://example.org/4", "doi": "10.1000/missing", "content": "Text 4."},
        {"title": "P5", "url": "https://example.org/5", "doi": "10.1000/five", "content": "Text 5."},
    ]

    t0 = time.monotonic()
    await agent._perform_grounding_check(
        {"task_id": "t_a4_doi", "report_content": "# Synthesis\n\n## 1. Summary\nPlain.", "sources": sources}
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.8
    assert sorted(called_dois) == [
        "10.1000/bad",
        "10.1000/missing",
        "10.1000/one",
        "10.1000/two",
        "10.1000/five",
    ] or set(called_dois) == {
        "10.1000/one",
        "10.1000/two",
        "10.1000/bad",
        "10.1000/missing",
        "10.1000/five",
    }
    assert len(called_dois) == 5

    data = [m for m in fake_bus.messages if m.msg_type == ACPMsgType.DATA_SUBMIT][0].payload["data"]
    verified = {item["doi"] for item in data["doi_verifications"]}
    assert verified == {"10.1000/one", "10.1000/two", "10.1000/five"}


# ---------------------------------------------------------------------------
# A5. CORE_API_KEY Authorization header
# ---------------------------------------------------------------------------


async def test_a5_core_api_key_sent_when_configured_and_omitted_when_unset(fake_bus, monkeypatch):
    agent = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    core_url = "https://api.core.ac.uk/v3/search/works"
    long_abs = "Detailed experimental study of core repository extraction with long text. " * 10

    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, core_url, json={"results": [{"abstract": long_abs}]}, status=200)
        monkeypatch.setenv("CORE_API_KEY", "secret-core-token-999")
        out_with_key = await agent._fetch_core_open_access_text("Scaling Paper")
        assert out_with_key is not None
        assert rsps.calls[0].request.headers.get("Authorization") == "Bearer secret-core-token-999"

    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, core_url, json={"results": [{"abstract": long_abs}]}, status=200)
        monkeypatch.delenv("CORE_API_KEY", raising=False)
        out_without_key = await agent._fetch_core_open_access_text("Scaling Paper")
        assert out_without_key is not None
        assert "Authorization" not in rsps.calls[0].request.headers


# ---------------------------------------------------------------------------
# A6. Search agent model fallback & single lazy AsyncGroq client
# ---------------------------------------------------------------------------


async def test_a6_search_agent_falls_back_on_model_error_and_reuses_client(fake_bus, mock_groq, monkeypatch):
    monkeypatch.setenv("GROQ_MODEL", "qwen/qwen3.8-27b")
    agent = AsyncSearchAgent("search_agent", fake_bus, {})

    # 1. Query expansion falls back to secondary model when primary fails
    mock_groq.queue_responses(
        [
            RuntimeError("429 Too Many Requests"),
            'QUERY: ("neural scaling" AND transformers)',
        ]
    )
    expanded = await agent._expand_query_with_llm("neural scaling", "standard")
    assert expanded == '("neural scaling" AND transformers)'
    assert [c["model"] for c in mock_groq.calls] == ["qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
    client_after_first = agent.groq_client
    assert client_after_first is not None

    # 2. All models fail -> degrades gracefully to raw query while reusing same client
    mock_groq.calls.clear()
    mock_groq.queue_responses([RuntimeError("429"), RuntimeError("503")])
    fallback_q = await agent._expand_query_with_llm("raw fallback query", "standard")
    assert fallback_q == "raw fallback query"
    assert agent.groq_client is client_after_first

    # 3. Relevance filter falls back to secondary model on error and degrades to raw list if all fail
    sample_papers = [
        {"title": "Relevant Paper", "abstract": "Discusses transformers.", "url": "https://example.org/1"},
        {"title": "Off-topic Paper", "abstract": "Botany.", "url": "https://example.org/2"},
    ]
    mock_groq.calls.clear()
    mock_groq.queue_responses([RuntimeError("429 rate limit"), "[0]"])
    filtered = await agent._filter_relevant_papers_with_llm("transformers", list(sample_papers))
    assert len(filtered) == 1
    assert filtered[0]["title"] == "Relevant Paper"
    assert [c["model"] for c in mock_groq.calls] == ["qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
    assert agent.groq_client is client_after_first

    mock_groq.calls.clear()
    mock_groq.queue_responses([RuntimeError("429"), RuntimeError("500")])
    unfiltered = await agent._filter_relevant_papers_with_llm("transformers", list(sample_papers))
    assert len(unfiltered) == 2


# ---------------------------------------------------------------------------
# A7. Unreachable code removal
# ---------------------------------------------------------------------------


async def test_a7_unreachable_branches_removed(fake_bus):
    search_src = (PROJECT_ROOT / "src" / "agents" / "async_search_agent.py").read_text(encoding="utf-8")
    assert "broaden_perspectives" not in search_src

    synth_src = (PROJECT_ROOT / "src" / "agents" / "async_synthesis_agent.py").read_text(encoding="utf-8")
    assert 'data_type == "search_results"' not in synth_src

    synth = AsyncSynthesisAgent("synthesis_agent", fake_bus, {})
    called = False

    async def _fail_if_called(*args, **kwargs):
        nonlocal called
        called = True

    synth._synthesize_research_report = _fail_if_called  # type: ignore[method-assign]
    await synth.handle_message(
        ACPMessage(
            sender_id="search_agent",
            receiver_id="synthesis_agent",
            msg_type=ACPMsgType.DATA_SUBMIT,
            task_id="t_a7",
            payload=DataSubmitPayload(data_type="search_results", data={"query": "q"}, task_id="t_a7").model_dump(),
        )
    )
    assert called is False


# ---------------------------------------------------------------------------
# A8. Docs & script env var configuration
# ---------------------------------------------------------------------------


def _load_script_module(rel_path: str, mod_name: str, monkeypatch: pytest.MonkeyPatch):
    import sys
    import types

    if "psutil" not in sys.modules:
        monkeypatch.setitem(sys.modules, "psutil", types.ModuleType("psutil"))
    if "aiohttp" not in sys.modules:
        fake_aiohttp = types.ModuleType("aiohttp")

        class _FakeClientSession:
            pass

        class _FakeBasicAuth:
            def __init__(self, login: str = "", password: str = ""):
                self.login = login
                self.password = password

        class _FakeClientTimeout:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        fake_aiohttp.ClientSession = _FakeClientSession  # type: ignore[attr-defined]
        fake_aiohttp.BasicAuth = _FakeBasicAuth  # type: ignore[attr-defined]
        fake_aiohttp.ClientTimeout = _FakeClientTimeout  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

    spec = importlib.util.spec_from_file_location(mod_name, PROJECT_ROOT / rel_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a8_docs_and_scripts_match_code(monkeypatch):
    contributing = (PROJECT_ROOT / "docs" / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "RUN_IN_PROCESS_AGENTS" in contributing
    assert "ENABLE_IN_PROCESS_AGENTS" not in contributing

    api_ref = (PROJECT_ROOT / "docs" / "API_REFERENCE.md").read_text(encoding="utf-8")
    assert '"grounding_check_results"' in api_ref
    assert '"grounding_results"' not in api_ref
    assert "sentinelarc.dlx" in api_ref
    assert "`sentinelarc.dlx` (`topic`" in api_ref

    monkeypatch.setenv("SYNAPSE_API_URL", "http://api.example.test:9001/")
    monkeypatch.setenv("RABBITMQ_MGMT_URL", "http://rmq.example.test:15673/")

    perf_mod = _load_script_module("scripts/performance_test.py", "scripts_perf_r3", monkeypatch)
    assert "docker-compose.yml" in (perf_mod.__doc__ or "")
    tester = perf_mod.PerformanceTester()
    assert tester.endpoints["agents_health"] == "http://api.example.test:9001/health"
    assert tester.endpoints["rabbitmq_overview"] == "http://rmq.example.test:15673/api/overview"

    mon_mod = _load_script_module("scripts/monitor_system.py", "scripts_mon_r3", monkeypatch)
    assert "docker-compose.yml" in (mon_mod.__doc__ or "")
    monitor = mon_mod.SystemMonitor()
    assert monitor.endpoints["agents_health"] == "http://api.example.test:9001/health"
    assert monitor.rabbitmq_mgmt_url == "http://rmq.example.test:15673"

    integ_mod = _load_script_module("scripts/integration_test.py", "scripts_integ_r3", monkeypatch)
    assert "docker-compose.yml" in (integ_mod.__doc__ or "")
    integ_src = (PROJECT_ROOT / "scripts" / "integration_test.py").read_text(encoding="utf-8")
    assert "RABBITMQ_MGMT_URL" in integ_src
    assert "SYNAPSE_API_URL" in integ_src


# ---------------------------------------------------------------------------
# Part B. Non-root Docker containers & 0640/0750 file permissions
# ---------------------------------------------------------------------------


def test_b_dockerfiles_run_as_non_root_uid_10001():
    for rel in ("docker/agents.Dockerfile", "docker/streamlit.Dockerfile"):
        text = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        user_lines = [
            line.strip().split(None, 1)[1].strip()
            for line in text.splitlines()
            if line.strip().upper().startswith("USER ")
        ]
        assert user_lines, f"{rel} has no USER instruction"
        last_user = user_lines[-1]
        assert last_user not in ("root", "0", "0:0"), f"{rel} ends with root USER {last_user!r}"
        assert last_user == "10001:10001", f"{rel} expected USER 10001:10001, got {last_user!r}"
        assert "10001" in text and "app" in text

    prod_doc = (PROJECT_ROOT / "docs" / "PRODUCTION_DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "Before deploying this version" in prod_doc
    assert "sudo chown -R 10001:10001 data output" in prod_doc


async def test_b_file_save_sets_0640_file_and_0750_dir_permissions(fake_bus, tmp_path, monkeypatch):
    from src.agents.async_file_save_agent import AsyncFileSaveAgent

    root_dir = tmp_path / "out_root"
    root_dir.mkdir(mode=0o750)
    monkeypatch.setenv("ALLOWED_ROOTS", str(root_dir))

    agent = AsyncFileSaveAgent("file_save_agent", fake_bus, {})
    target = root_dir / "reports" / "42" / "report_0640.md"
    await agent._save_file_securely(
        {
            "task_id": "t_b_perms",
            "user_id": 42,
            "query": "permissions test",
            "content": "# Report\n\nContent.",
            "file_path": str(target),
            "sources": [],
        }
    )

    assert target.exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert stat.S_IMODE(target.with_suffix(".meta.json").stat().st_mode) == 0o640
    assert stat.S_IMODE(target.with_suffix(".html").stat().st_mode) == 0o640
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o750
    assert stat.S_IMODE(target.parent.parent.stat().st_mode) == 0o750
