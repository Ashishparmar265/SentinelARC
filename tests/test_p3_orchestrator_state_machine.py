"""Part 3: Orchestrator state machine tests via FakeMessageBus (happy path + failure & timeout at every stage)."""

from pathlib import Path
import pytest
from freezegun import freeze_time

from tests.conftest import FakeMessageBus
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent
from src.agents.async_file_save_agent import AsyncFileSaveAgent
from src.database import SessionLocal, Report, Workflow
from src.protocols.acp_schema import ACPMessage, ACPMsgType, StatusUpdatePayload


async def _wire_swarm(bus: FakeMessageBus):
    orch = AsyncOrchestratorAgent("orchestrator", bus, {})
    search = AsyncSearchAgent("search_agent", bus, {})
    extract = AsyncExtractionAgent("extraction_agent", bus, {})
    fc = AsyncFactCheckerAgent("fact_checker_agent", bus, {})
    synth = AsyncSynthesisAgent("synthesis_agent", bus, {})
    fs = AsyncFileSaveAgent("file_save_agent", bus, {})

    agents = [orch, search, extract, fc, synth, fs]
    for ag in agents:
        await bus.subscribe_agent(ag.agent_id, ag.handle_message)
    return {ag.agent_id: ag for ag in agents}


async def test_orchestrator_happy_path_end_to_end(tmp_path, monkeypatch, mock_groq, mock_http, temp_db):
    monkeypatch.chdir(tmp_path)
    bus = FakeMessageBus(auto_dispatch=True)
    mock_groq.queue_responses([
        "HYDE: Transformers achieve high accuracy on benchmarks.\nQUERY: transformers",
        "[0]",
        "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.92\nNUMERICAL_MATCH: True\nGROUNDING_QUOTE: 95.4% accuracy\nREASONING: Grounded.",
        "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.90\nNUMERICAL_MATCH: True\nGROUNDING_QUOTE: 92.1% accuracy\nREASONING: Grounded.",
        "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.88\nNUMERICAL_MATCH: True\nGROUNDING_QUOTE: benchmark results\nREASONING: Grounded.",
        "NLI_VERDICT: ENTAILMENT\nNLI_CONFIDENCE: 0.88\nNUMERICAL_MATCH: True\nGROUNDING_QUOTE: clinical abstract\nREASONING: Grounded.",
        (
            "## 1. 📌 Executive Summary & Key Takeaways\nSummary.\n\n"
            "## 2. 🏆 Landmark Papers & Core Foundations\n[Foundational Study on Empirical Evaluation](https://example.org/paper1.pdf).\n\n"
            "## 3. 📊 Methods Comparison & Proven Benchmarks\nComparison.\n\n"
            "## 4. ⚖️ Key Debates, Trade-Offs & Disagreements\nDebates.\n\n"
            "## 5. 🚀 Future Directions & Real-World Challenges\nFuture."
        ),
    ])

    swarm = await _wire_swarm(bus)
    orch = swarm["orchestrator"]

    await orch.start_research("transformer benchmarks", user_id=1, task_id="t_e2e_ok")
    await bus.drain()

    db = SessionLocal()
    wf = db.query(Workflow).filter_by(task_id="t_e2e_ok").first()
    rep = db.query(Report).filter_by(user_id=1).first()
    db.close()

    assert wf is not None
    assert wf.status == "completed"
    assert wf.stage == "completed"
    assert rep is not None
    assert Path(rep.file_path).exists()


@pytest.mark.parametrize(
    "stage,agent_id,fail_status",
    [
        ("search", "search_agent", "search_failed: upstream unavailable"),
        ("extraction", "extraction_agent", "extraction_failed: corrupt PDF"),
        ("fact_check", "fact_checker_agent", "fact_check_failed: NLI crash"),
        ("synthesis", "synthesis_agent", "synthesis_failed: LLM quota exceeded"),
        ("save", "file_save_agent", "file_save_failed: disk error"),
    ],
)
async def test_failure_injected_at_each_stage_produces_failed_status_and_fallback(
    stage, agent_id, fail_status, tmp_path, monkeypatch, temp_db
):
    monkeypatch.chdir(tmp_path)
    bus = FakeMessageBus(auto_dispatch=True)
    orch = AsyncOrchestratorAgent("orchestrator", bus, {})
    fs = AsyncFileSaveAgent("file_save_agent", bus, {})
    await bus.subscribe_agent("orchestrator", orch.handle_message)
    await bus.subscribe_agent("file_save_agent", fs.handle_message)

    await orch.start_research("causal inference", user_id=2, task_id=f"t_fail_{stage}")
    wf = orch.active_workflows[f"t_fail_{stage}"]
    orch._set_stage(wf, stage)
    wf["search_results"] = [{"title": "Causal Paper", "url": "https://example.org/causal", "abstract": "Causal study"}]

    await orch.handle_message(ACPMessage(
        sender_id=agent_id,
        receiver_id="orchestrator",
        msg_type=ACPMsgType.STATUS_UPDATE,
        payload=StatusUpdatePayload(status=fail_status, progress=0.0, task_id=f"t_fail_{stage}").model_dump(),
    ))
    await bus.drain()

    db = SessionLocal()
    row = db.query(Workflow).filter_by(task_id=f"t_fail_{stage}").first()
    reports = db.query(Report).filter_by(user_id=2).all()
    db.close()

    assert row.status == "failed"
    assert fail_status in (row.error or "")
    assert "Fallback" in wf["synthesis_report"]["report_content"]

    md_files = list((tmp_path / "output" / "reports" / "2").glob("research_report_*.md"))
    assert len(md_files) >= 1
    if stage != "save":
        assert len(reports) >= 1


@pytest.mark.parametrize(
    "stage,env_var,timeout_sec",
    [
        ("search", "STAGE_TIMEOUT_SEARCH", 30),
        ("extraction", "STAGE_TIMEOUT_EXTRACTION", 90),
        ("fact_check", "STAGE_TIMEOUT_FACT_CHECK", 90),
        ("synthesis", "STAGE_TIMEOUT_SYNTHESIS", 120),
        ("save", "STAGE_TIMEOUT_SAVE", 30),
    ],
)
async def test_timeout_injected_at_each_stage_produces_timed_out_and_fallback(
    stage, env_var, timeout_sec, tmp_path, monkeypatch, temp_db
):
    monkeypatch.chdir(tmp_path)
    bus = FakeMessageBus(auto_dispatch=True)
    orch = AsyncOrchestratorAgent("orchestrator", bus, {})
    fs = AsyncFileSaveAgent("file_save_agent", bus, {})
    await bus.subscribe_agent("orchestrator", orch.handle_message)
    await bus.subscribe_agent("file_save_agent", fs.handle_message)

    with freeze_time("2026-10-01 00:00:00") as frozen:
        tid = f"t_to_{stage}"
        await orch.start_research("mechanistic interpretability", user_id=3, task_id=tid)
        wf = orch.active_workflows[tid]
        orch._set_stage(wf, stage)
        wf["search_results"] = [{"title": "Interp Paper", "url": "https://example.org/interp", "abstract": "Circuits"}]

        frozen.move_to(f"2026-10-01 00:0{timeout_sec // 60}:{(timeout_sec % 60) + 2:02d}")
        await orch.check_stage_timeouts()
        await bus.drain()

        db = SessionLocal()
        row = db.query(Workflow).filter_by(task_id=tid).first()
        reports = db.query(Report).filter_by(user_id=3).all()
        db.close()

        assert row.status == "timed_out"
        assert stage in (row.error or "").lower()
        assert "Fallback" in wf["synthesis_report"]["report_content"]
        assert len(reports) >= 1
        assert Path(reports[0].file_path).exists()
