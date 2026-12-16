"""Tests for B2 + A1 Path A: startup stale workflow cleanup, resume on restart, and limit ignoring."""

from datetime import datetime, timedelta, timezone
from freezegun import freeze_time

import async_main
from src.agents.async_orchestrator import AsyncOrchestratorAgent
from src.database import SessionLocal, Workflow


async def test_orchestrator_start_fails_stale_orphans_and_resumes_fresh_workflows(fake_bus, temp_db):
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    db.add(Workflow(
        task_id="stale_orphan_1",
        user_id=9,
        query="old interrupted topic",
        status="in_progress",
        stage="extraction",
        created_at=now - timedelta(minutes=30),
        updated_at=now - timedelta(minutes=30),
    ))
    db.add(Workflow(
        task_id="fresh_active_1",
        user_id=9,
        query="resumable topic",
        status="in_progress",
        stage="extraction",
        created_at=now - timedelta(minutes=1),
        updated_at=now - timedelta(minutes=1),
    ))
    db.add(Workflow(
        task_id="done_1",
        user_id=9,
        query="finished topic",
        status="completed",
        stage="completed",
    ))
    db.commit()
    db.close()

    orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
    await orch.start()
    try:
        db = SessionLocal()
        stale = db.query(Workflow).filter_by(task_id="stale_orphan_1").first()
        fresh = db.query(Workflow).filter_by(task_id="fresh_active_1").first()
        done = db.query(Workflow).filter_by(task_id="done_1").first()
        assert stale.status == "failed"
        assert stale.error == "Interrupted by server restart"
        assert fresh.status == "in_progress"
        assert "fresh_active_1" in orch.active_workflows
        assert done.status == "completed"
        db.close()
    finally:
        await orch.stop()


def test_check_workflow_limits_ignores_stale_in_progress_rows(temp_db, monkeypatch):
    with freeze_time("2026-11-01 12:00:00") as frozen:
        now = datetime.now(timezone.utc)
        db = SessionLocal()
        db.add(Workflow(
            task_id="stale_u9",
            user_id=9,
            query="stale query",
            status="in_progress",
            stage="search",
            created_at=now - timedelta(minutes=20),
            updated_at=now - timedelta(minutes=20),
        ))
        db.commit()
        db.close()

        # Default STALE_WORKFLOW_MINUTES=15 -> 20-minute-old row must be ignored
        assert async_main.check_workflow_limits(9, {}) is None

        # Fresh in_progress row (< 15 min) must still block user 9
        db = SessionLocal()
        db.add(Workflow(
            task_id="fresh_u9",
            user_id=9,
            query="fresh query",
            status="in_progress",
            stage="search",
            created_at=now - timedelta(minutes=5),
            updated_at=now - timedelta(minutes=5),
        ))
        db.commit()
        db.close()
        assert async_main.check_workflow_limits(9, {}) is not None

        # Env-configurable STALE_WORKFLOW_MINUTES=3 -> 5-minute-old row is now stale too
        monkeypatch.setenv("STALE_WORKFLOW_MINUTES", "3")
        frozen.move_to("2026-11-01 12:00:01")
        assert async_main.check_workflow_limits(9, {}) is None
