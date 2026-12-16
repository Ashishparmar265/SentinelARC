"""Tests for L4: Streamlit stepper driven by real workflows DB stage/status."""

from pathlib import Path

import pytest

import src.database as db_mod
import streamlit_app


def test_stepper_helpers_exist_and_no_time_based_stepper():
    assert hasattr(streamlit_app, "compute_stepper_state")
    assert hasattr(streamlit_app, "get_workflow_progress")
    src_text = (Path(__file__).resolve().parent.parent / "streamlit_app.py").read_text(encoding="utf-8")
    assert "elapsed < 6" not in src_text
    assert "elapsed < 16" not in src_text


@pytest.mark.parametrize(
    "stage,expected_idx",
    [
        ("search", 0),
        ("extraction", 1),
        ("synthesis", 2),
        ("grounding_check", 3),
        ("save", 4),
    ],
)
def test_compute_stepper_state_follows_db_stage(stage, expected_idx):
    state = streamlit_app.compute_stepper_state(stage=stage, status="in_progress")
    assert state["active_index"] == expected_idx
    assert state["should_poll"] is True
    assert state["is_terminal"] is False
    assert state["step_classes"][expected_idx] == "step-active"
    for i in range(expected_idx):
        assert state["step_classes"][i] == "step-done"


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "timed_out", "cancelled"])
def test_compute_stepper_state_stops_polling_on_terminal_status(terminal_status):
    state = streamlit_app.compute_stepper_state(stage="extraction", status=terminal_status)
    assert state["is_terminal"] is True
    assert state["should_poll"] is False


def test_get_workflow_progress_returns_stage_status_and_error(temp_db):
    db = db_mod.SessionLocal()
    db.add(db_mod.Workflow(
        task_id="t_l4_1",
        user_id=10,
        query="test q",
        status="failed",
        stage="grounding_check",
        error="Crossref timeout",
    ))
    db.commit()
    db.close()

    wf = streamlit_app.get_workflow_progress(user_id=10, task_id="t_l4_1")
    assert wf is not None
    assert wf["status"] == "failed"
    assert wf["stage"] == "grounding_check"
    assert wf["error"] == "Crossref timeout"

    # Multi-tenant guard: another user cannot read user 10's workflow
    assert streamlit_app.get_workflow_progress(user_id=99, task_id="t_l4_1") is None
