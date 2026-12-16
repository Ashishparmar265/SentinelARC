"""Tests for S6: no committed default credentials and required RABBITMQ_URL."""

from pathlib import Path

import pytest

import async_main


def test_no_synapse123_in_runtime_configs_or_docs():
    root = Path(__file__).resolve().parent.parent
    files_to_check = [
        root / "docker-compose.yml",
        root / "docker-compose.optimized.yml",
        root / "async_main.py",
        root / ".env.example",
        root / "docs" / "ENVIRONMENT_VARIABLES.md",
    ]
    files_to_check.extend((root / "deploy" / "k8s-experimental").glob("*.yaml"))

    for path in files_to_check:
        text = path.read_text(encoding="utf-8")
        assert "synapse123" not in text, f"Found hardcoded default password in {path}"


def test_k8s_manifests_moved_to_experimental_dir():
    root = Path(__file__).resolve().parent.parent
    assert not (root / "k8s").exists()
    readme = root / "deploy" / "k8s-experimental" / "README.md"
    assert readme.exists()
    assert "unmaintained" in readme.read_text(encoding="utf-8").lower()


async def test_initialize_system_requires_rabbitmq_url(monkeypatch):
    monkeypatch.delenv("RABBITMQ_URL", raising=False)
    monkeypatch.setattr(async_main, "load_dotenv", lambda: None)
    monkeypatch.setitem(async_main.state, "initialized", False)
    with pytest.raises(RuntimeError, match="RABBITMQ_URL"):
        await async_main.initialize_system()
