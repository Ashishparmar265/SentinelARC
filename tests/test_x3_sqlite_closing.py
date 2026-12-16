"""Regression tests for X3: every sqlite3.connect call in src/ uses contextlib.closing."""

import ast
import gc
from pathlib import Path

from src.agents.async_extraction_agent import AsyncExtractionAgent
from src.agents.async_fact_checker_agent import AsyncFactCheckerAgent
from src.agents.async_search_agent import AsyncSearchAgent
from src.agents.async_synthesis_agent import AsyncSynthesisAgent

REPO_ROOT = Path(__file__).resolve().parent.parent


def _is_sqlite_connect(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "connect"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "sqlite3"
    )


def test_all_src_sqlite_connect_calls_wrapped_in_closing():
    for py_file in (REPO_ROOT / "src").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        closing_wrapped_ids = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "closing"
                and node.args
                and _is_sqlite_connect(node.args[0])
            ):
                closing_wrapped_ids.add(id(node.args[0]))

        for node in ast.walk(tree):
            if _is_sqlite_connect(node) and id(node) not in closing_wrapped_ids:
                raise AssertionError(
                    f"sqlite3.connect without contextlib.closing at {py_file}:{node.lineno}"
                )


def test_agent_sqlite_cache_operations_leave_no_unclosed_connections(temp_db, fake_bus, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    search = AsyncSearchAgent("search_agent", fake_bus, {})
    search._save_cache("q", [{"title": "Paper", "url": "https://arxiv.org/abs/1", "citations": 1, "year": 2024}])
    assert search._check_cache("q") is not None

    ext = AsyncExtractionAgent("extraction_agent", fake_bus, {})
    ext._save_doc_cache(
        "https://arxiv.org/abs/1",
        {"url": "https://arxiv.org/abs/1", "title": "Paper", "content": "text " * 50, "word_count": 50},
    )
    assert ext._check_doc_cache("https://arxiv.org/abs/1") is not None

    fc = AsyncFactCheckerAgent("fact_checker_agent", fake_bus, {})
    fc._save_fact_cache("h1", "claim", "premise", {"nli_verdict": "ENTAILMENT", "nli_confidence": 0.9})
    assert fc._check_fact_cache("h1") is not None

    syn = AsyncSynthesisAgent("synthesis_agent", fake_bus, {})
    syn._save_synthesis_cache("s1", "q", "# Report\nDetails", 20, 1)
    assert syn._check_synthesis_cache("s1") is not None

    gc.collect()
