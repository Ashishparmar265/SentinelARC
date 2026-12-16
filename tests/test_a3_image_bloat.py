"""Tests for A3: no Node 22, Playwright, Chromium, or unused bloat packages."""

from pathlib import Path


def test_agents_dockerfile_has_no_node_playwright_or_chromium():
    root = Path(__file__).resolve().parent.parent
    df = (root / "docker" / "agents.Dockerfile").read_text(encoding="utf-8").lower()
    for term in ("nodesource", "nodejs", "npm ", "playwright", "chromium"):
        assert term not in df, f"Found {term!r} in docker/agents.Dockerfile"


def test_requirements_agents_has_no_unused_mcp_langchain_playwright_or_pika():
    root = Path(__file__).resolve().parent.parent
    reqs = [
        line.strip().lower()
        for line in (root / "docker" / "requirements-agents.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for pkg in ("mcp", "langchain-mcp-adapters", "langchain-openai", "playwright", "pika"):
        assert all(not r.startswith(pkg) or r.startswith("aio-pika") for r in reqs), (
            f"Found unused package {pkg!r} in docker/requirements-agents.txt"
        )
