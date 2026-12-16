"""Tests for A4: General AI chat routed through Groq, Ollama removed from runtime/image."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import responses
from fastapi.testclient import TestClient

import async_main
import streamlit_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_ollama_removed_from_dockerfile_requirements_and_async_main():
    dockerfile = (REPO_ROOT / "docker" / "agents.Dockerfile").read_text()
    assert "ollama/ollama" not in dockerfile
    assert "/bin/ollama" not in dockerfile

    reqs = (REPO_ROOT / "docker" / "requirements-agents.txt").read_text()
    req_lines = [
        line.strip().lower() for line in reqs.splitlines() if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(line == "ollama" or line.startswith("ollama==") for line in req_lines)

    main_src = (REPO_ROOT / "async_main.py").read_text()
    assert "ollama" not in main_src.lower()


def test_general_chat_missing_groq_key_returns_clean_503(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "k-a4")
    monkeypatch.setenv("ALLOWED_CHAT_MODELS", "qwen/qwen3.8-27b")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setitem(async_main.state, "orchestrator", MagicMock(start_research=AsyncMock()))
    monkeypatch.setitem(async_main.state, "initialized", True)

    client = TestClient(async_main.app)
    resp = client.post(
        "/general_chat",
        json={"query": "Explain transformers", "model": "qwen/qwen3.8-27b", "history": [], "user_id": 1},
        headers={"X-Internal-Key": "k-a4"},
    )
    assert resp.status_code == 503
    assert "GROQ_API_KEY" in resp.json()["detail"]


def test_general_chat_unavailable_model_returns_502_without_stack_trace(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "k-a4")
    monkeypatch.setenv("ALLOWED_CHAT_MODELS", "qwen/qwen3.8-27b")
    monkeypatch.setenv("GROQ_API_KEY", "fake-key")
    monkeypatch.setitem(async_main.state, "orchestrator", MagicMock(start_research=AsyncMock()))
    monkeypatch.setitem(async_main.state, "initialized", True)

    class _FailingCompletions:
        async def create(self, **kwargs):
            raise RuntimeError("model_not_found at /internal/stack/frame.py line 99")

    class _FailingAsyncGroq:
        def __init__(self, api_key=None):
            self.chat = MagicMock(completions=_FailingCompletions())

    import groq
    monkeypatch.setattr(groq, "AsyncGroq", _FailingAsyncGroq)

    client = TestClient(async_main.app)
    resp = client.post(
        "/general_chat",
        json={"query": "hi", "model": "qwen/qwen3.8-27b", "history": [], "user_id": 1},
        headers={"X-Internal-Key": "k-a4"},
    )
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "currently unavailable" in detail
    assert "Traceback" not in detail
    assert "frame.py" not in detail


def test_streamlit_trigger_general_ai_surfaces_clean_backend_error(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "ui-key")
    monkeypatch.setattr(streamlit_app, "API_URL", "http://agents.local:8000")

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.POST,
            "http://agents.local:8000/general_chat",
            json={"detail": "Chat model 'qwen/qwen3.8-27b' is currently unavailable."},
            status=502,
        )
        try:
            list(streamlit_app.trigger_general_ai("hi", "qwen/qwen3.8-27b", [], user_id=1))
            raise AssertionError("Expected RuntimeError on 502 error response")
        except RuntimeError as exc:
            assert "currently unavailable" in str(exc)
