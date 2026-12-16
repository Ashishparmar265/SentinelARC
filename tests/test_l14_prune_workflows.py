"""Tests for L14: _prune_old_workflows prunes failed, cancelled, timed_out older than 1 hour."""

from datetime import UTC, datetime, timedelta

from freezegun import freeze_time

from src.agents.async_orchestrator import AsyncOrchestratorAgent


def test_prune_old_workflows_removes_terminal_errors_older_than_1h(fake_bus):
    with freeze_time("2026-08-01 12:00:00"):
        now = datetime.now(UTC)
        old_ts = now - timedelta(hours=1, minutes=5)
        recent_ts = now - timedelta(minutes=30)

        orch = AsyncOrchestratorAgent("orchestrator", fake_bus, {})
        orch.active_workflows = {
            "active_old": {
                "task_id": "active_old",
                "status": "in_progress",
                "updated_at": old_ts,
                "start_time": old_ts,
            },
            "failed_old": {"task_id": "failed_old", "status": "failed", "updated_at": old_ts, "start_time": old_ts},
            "cancelled_old": {
                "task_id": "cancelled_old",
                "status": "cancelled",
                "updated_at": old_ts,
                "start_time": old_ts,
            },
            "timed_out_old": {
                "task_id": "timed_out_old",
                "status": "timed_out",
                "updated_at": old_ts,
                "start_time": old_ts,
            },
            "failed_recent": {
                "task_id": "failed_recent",
                "status": "failed",
                "updated_at": recent_ts,
                "start_time": recent_ts,
            },
            "cancelled_recent": {
                "task_id": "cancelled_recent",
                "status": "cancelled",
                "updated_at": recent_ts,
                "start_time": recent_ts,
            },
            "timed_out_recent": {
                "task_id": "timed_out_recent",
                "status": "timed_out",
                "updated_at": recent_ts,
                "start_time": recent_ts,
            },
            "completed_recent": {
                "task_id": "completed_recent",
                "status": "completed",
                "updated_at": recent_ts,
                "start_time": recent_ts,
            },
        }

        orch._prune_old_workflows(max_workflows=500)

        assert "failed_old" not in orch.active_workflows
        assert "cancelled_old" not in orch.active_workflows
        assert "timed_out_old" not in orch.active_workflows

        assert "active_old" in orch.active_workflows
        assert "failed_recent" in orch.active_workflows
        assert "cancelled_recent" in orch.active_workflows
        assert "timed_out_recent" in orch.active_workflows
        assert "completed_recent" in orch.active_workflows
