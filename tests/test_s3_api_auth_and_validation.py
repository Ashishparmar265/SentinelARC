"""Tests for S3: X-Internal-Key authentication and request validation on async_main."""

from unittest.mock import AsyncMock, MagicMock

import pytest
import responses
from fastapi.testclient import TestClient

import async_main
import streamlit_app


@pytest.fixture
def configured_api(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "super-secret-internal-key")
    monkeypatch.setenv("ALLOWED_CHAT_MODELS", "qwen/qwen3.8-27b")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    mock_orch = MagicMock()
    mock_orch.start_research = AsyncMock()
    monkeypatch.setitem(async_main.state, "orchestrator", mock_orch)
    monkeypatch.setitem(async_main.state, "initialized", True)
    return mock_orch


def test_startup_refuses_without_internal_api_key(monkeypatch):
    monkeypatch.delenv("INTERNAL_API_KEY", raising=False)
    monkeypatch.setattr(async_main, "load_dotenv", lambda: None)
    with pytest.raises(RuntimeError, match="INTERNAL_API_KEY"):
        async_main.validate_required_env()


def test_health_open_without_internal_key(configured_api):
    client = TestClient(async_main.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_research_requires_valid_internal_key(configured_api):
    client = TestClient(async_main.app)
    payload = {"query": "quantum cryptography", "user_id": 1}

    assert client.post("/research", json=payload).status_code == 401
    assert client.post("/research", json=payload, headers={"X-Internal-Key": "wrong"}).status_code == 401

    ok = client.post("/research", json=payload, headers={"X-Internal-Key": "super-secret-internal-key"})
    assert ok.status_code == 200
    assert ok.json()["status"] == "task_received"


def test_research_query_constraints(configured_api):
    client = TestClient(async_main.app)
    headers = {"X-Internal-Key": "super-secret-internal-key"}

    assert client.post("/research", json={"query": "", "user_id": 1}, headers=headers).status_code == 422
    assert client.post("/research", json={"query": "   ", "user_id": 1}, headers=headers).status_code == 422
    assert client.post("/research", json={"query": "x" * 1001, "user_id": 1}, headers=headers).status_code == 422
    assert client.post("/research", json={"query": "x" * 1000, "user_id": 1}, headers=headers).status_code == 200


def test_general_chat_auth_model_allowlist_and_limits(configured_api, monkeypatch):
    client = TestClient(async_main.app)
    headers = {"X-Internal-Key": "super-secret-internal-key"}

    # Auth required
    assert (
        client.post(
            "/general_chat",
            json={"query": "hi", "model": "qwen/qwen3.8-27b", "history": [], "user_id": 1},
        ).status_code
        == 401
    )

    # Disallowed model -> 400
    bad_model = client.post(
        "/general_chat",
        json={"query": "hi", "model": "mistral", "history": [], "user_id": 1},
        headers=headers,
    )
    assert bad_model.status_code == 400

    # History > 20 -> 422
    too_much_history = client.post(
        "/general_chat",
        json={
            "query": "hi",
            "model": "qwen/qwen3.8-27b",
            "history": [{"type": "user", "content": "m"}] * 21,
            "user_id": 1,
        },
        headers=headers,
    )
    assert too_much_history.status_code == 422

    # Query > 4000 -> 422
    too_long_query = client.post(
        "/general_chat",
        json={"query": "a" * 4001, "model": "qwen/qwen3.8-27b", "history": [], "user_id": 1},
        headers=headers,
    )
    assert too_long_query.status_code == 422

    # Allowed model with mocked Groq AsyncGroq streaming client -> 200
    class _Delta:
        def __init__(self, content):
            self.content = content

    class _Choice:
        def __init__(self, content):
            self.delta = _Delta(content)

    class _Chunk:
        def __init__(self, content):
            self.choices = [_Choice(content)]

    class _FakeCompletions:
        async def create(self, **kwargs):
            async def _gen():
                yield _Chunk("hello")
            return _gen()

    class _FakeChat:
        def __init__(self):
            self.completions = _FakeCompletions()

    class _FakeAsyncGroq:
        def __init__(self, api_key=None):
            self.chat = _FakeChat()

    import groq
    monkeypatch.setattr(groq, "AsyncGroq", _FakeAsyncGroq)

    ok = client.post(
        "/general_chat",
        json={"query": "hi", "model": "qwen/qwen3.8-27b", "history": [], "user_id": 1},
        headers=headers,
    )
    assert ok.status_code == 200
    assert ok.text == "hello"


def test_streamlit_sends_internal_key_header(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "ui-secret-key")
    monkeypatch.setattr(streamlit_app, "API_URL", "http://agents.local:8000")

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.POST,
            "http://agents.local:8000/research",
            json={"status": "task_received", "task_id": "t1", "query": "test"},
            status=200,
        )
        rsps.add(
            responses.POST,
            "http://agents.local:8000/general_chat",
            body="chunk1",
            status=200,
        )

        res = streamlit_app.trigger_research("test", user_id=1)
        assert res["status"] == "task_received"
        assert rsps.calls[0].request.headers["X-Internal-Key"] == "ui-secret-key"

        chunks = list(streamlit_app.trigger_general_ai("hi", "qwen/qwen3.8-27b", [], user_id=1))
        assert chunks == ["chunk1"]
        assert rsps.calls[1].request.headers["X-Internal-Key"] == "ui-secret-key"
