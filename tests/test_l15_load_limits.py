"""Tests for L15: per-user concurrent/hourly limits and global workflow concurrency cap."""

import responses
from fastapi.testclient import TestClient
from freezegun import freeze_time

import async_main
import streamlit_app
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.database import SessionLocal, Workflow


def _setup_api_with_real_orchestrator(monkeypatch, fake_bus):
    monkeypatch.setenv("INTERNAL_API_KEY", "test-key-l15")
    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    monkeypatch.setitem(async_main.state, "orchestrator", orch)
    monkeypatch.setitem(async_main.state, "initialized", True)
    # Prevent BackgroundTasks from actually running search over bus in sync TestClient tests
    async def _noop_start(query, user_id, task_id=None):
        pass
    monkeypatch.setattr(orch, "start_research", _noop_start)
    return orch


def test_per_user_concurrent_limit_rejects_second_running_workflow(monkeypatch, fake_bus, temp_db):
    _setup_api_with_real_orchestrator(monkeypatch, fake_bus)
    client = TestClient(async_main.app)
    headers = {"X-Internal-Key": "test-key-l15"}

    r1 = client.post("/research", json={"query": "query 1", "user_id": 1, "task_id": "t_u1_1"}, headers=headers)
    assert r1.status_code == 200

    # User 1 second concurrent request -> rejected (429)
    r2 = client.post("/research", json={"query": "query 2", "user_id": 1, "task_id": "t_u1_2"}, headers=headers)
    assert r2.status_code == 429
    assert "active" in r2.json()["detail"].lower() or "running" in r2.json()["detail"].lower()

    # User 2 can still run concurrently
    r3 = client.post("/research", json={"query": "query 3", "user_id": 2, "task_id": "t_u2_1"}, headers=headers)
    assert r3.status_code == 200


def test_global_concurrent_workflow_cap_default_3(monkeypatch, fake_bus, temp_db):
    _setup_api_with_real_orchestrator(monkeypatch, fake_bus)
    client = TestClient(async_main.app)
    headers = {"X-Internal-Key": "test-key-l15"}

    for uid in (1, 2, 3):
        r = client.post(
            "/research",
            json={"query": f"q {uid}", "user_id": uid, "task_id": f"t_g_{uid}"},
            headers=headers,
        )
        assert r.status_code == 200

    # 4th global concurrent workflow -> rejected (default cap 3)
    r4 = client.post("/research", json={"query": "q 4", "user_id": 4, "task_id": "t_g_4"}, headers=headers)
    assert r4.status_code == 429
    detail_lower = r4.json()["detail"].lower()
    assert "3" in r4.json()["detail"] or "capacity" in detail_lower or "concurrent" in detail_lower


def test_per_user_hourly_limit_enforced_and_resets(monkeypatch, fake_bus, temp_db):
    monkeypatch.setenv("MAX_USER_WORKFLOWS_PER_HOUR", "2")
    _setup_api_with_real_orchestrator(monkeypatch, fake_bus)
    client = TestClient(async_main.app)
    headers = {"X-Internal-Key": "test-key-l15"}

    with freeze_time("2026-09-01 10:00:00") as frozen:
        # Insert 2 completed workflows for user 1 within this hour
        db = SessionLocal()
        db.add(Workflow(task_id="t_h_1", user_id=1, query="q1", status="completed", stage="completed"))
        db.add(Workflow(task_id="t_h_2", user_id=1, query="q2", status="completed", stage="completed"))
        db.commit()
        db.close()

        r_blocked = client.post("/research", json={"query": "q3", "user_id": 1, "task_id": "t_h_3"}, headers=headers)
        assert r_blocked.status_code == 429
        assert "hour" in r_blocked.json()["detail"].lower()

        frozen.move_to("2026-09-01 11:01:00")
        r_ok = client.post("/research", json={"query": "q3", "user_id": 1, "task_id": "t_h_3"}, headers=headers)
        assert r_ok.status_code == 200


def test_streamlit_trigger_research_surfaces_rejection_detail(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "test-key-l15")
    monkeypatch.setattr(streamlit_app, "API_URL", "http://agents.local:8000")

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.POST,
            "http://agents.local:8000/research",
            json={"detail": "You already have an active research workflow in progress."},
            status=429,
        )
        try:
            streamlit_app.trigger_research("test", user_id=1)
            raise AssertionError("Expected trigger_research to raise with rejection detail")
        except RuntimeError as exc:
            assert "active research workflow" in str(exc).lower()
