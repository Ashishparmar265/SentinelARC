"""Tests for P4: FastAPI lifespan handler (no deprecated on_event) and pypdf migration."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

import async_main

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_no_on_event_or_pypdf2_in_source_and_requirements():
    main_src = (REPO_ROOT / "async_main.py").read_text(encoding="utf-8")
    assert "on_event" not in main_src
    assert "lifespan=lifespan" in main_src

    ext_src = (REPO_ROOT / "src" / "agents" / "async_extraction_agent.py").read_text(encoding="utf-8")
    assert "PyPDF2" not in ext_src
    assert "pypdf" in ext_src

    reqs = (REPO_ROOT / "docker" / "requirements-agents.txt").read_text(encoding="utf-8")
    assert "PyPDF2" not in reqs
    assert "pypdf" in reqs


def test_fastapi_lifespan_initializes_and_cleans_up(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_KEY", "p4-secret-key")
    monkeypatch.setattr(async_main, "load_dotenv", lambda: None)

    fake_bus = MagicMock()
    fake_bus.is_connected = True
    fake_bus.disconnect = AsyncMock()

    async def _fake_init():
        async_main.state["message_bus"] = fake_bus
        async_main.state["agents"] = []
        async_main.state["orchestrator"] = None
        async_main.state["initialized"] = True

    monkeypatch.setattr(async_main, "initialize_system", _fake_init)
    monkeypatch.setitem(async_main.state, "initialized", False)
    monkeypatch.setitem(async_main.state, "message_bus", None)

    with TestClient(async_main.app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "healthy"

    fake_bus.disconnect.assert_awaited_once()
