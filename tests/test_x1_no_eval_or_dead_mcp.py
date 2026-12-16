"""Regression tests for X1: no eval() or dead SSE/MCP client code remains in src/."""

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_no_eval_calls_in_src():
    for py_file in (REPO_ROOT / "src").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "eval":
                raise AssertionError(f"Unsafe eval() call found in {py_file}:{node.lineno}")


def test_dead_mcp_client_removed_from_base_agent():
    import src.agents as agents_pkg
    from src.agents.async_base_agent import AsyncBaseAgent

    assert not hasattr(agents_pkg, "MCPClientMixin")
    assert not hasattr(AsyncBaseAgent, "call_mcp_tool")
    assert not hasattr(AsyncBaseAgent, "call_mcp_tool_streaming")
