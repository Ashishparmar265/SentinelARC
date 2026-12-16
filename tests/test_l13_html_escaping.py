"""Tests for L13: HTML escaping and MarkdownIt(html=False) in _generate_html_report."""

from pathlib import Path

from src.agents.async_file_save_agent import AsyncFileSaveAgent


def test_generate_html_report_escapes_interpolated_values_and_raw_html(fake_bus):
    agent = AsyncFileSaveAgent("file_save_agent", fake_bus, {})
    html_out = agent._generate_html_report(
        query='<script>alert("xss-q")</script>',
        content='# Safe Title\n\n<script>alert("xss-body")</script>\n\n<img src=x onerror=alert(1)>',
        task_id='<svg onload=alert(2)>',
        timestamp_str='<b>2026</b>',
    )

    assert '<script>alert("xss-q")</script>' not in html_out
    assert '<script>alert("xss-body")</script>' not in html_out
    assert '<img src=x onerror=alert(1)>' not in html_out
    assert '<svg onload=alert(2)>' not in html_out
    assert '&lt;script&gt;alert(&quot;xss-q&quot;)&lt;/script&gt;' in html_out
    assert '&lt;script&gt;alert(&quot;xss-body&quot;)&lt;/script&gt;' in html_out
    assert '&lt;svg onload=alert(2)&gt;' in html_out
    assert '&lt;b&gt;2026&lt;/b&gt;' in html_out


def test_markdown_it_commonmark_html_false_configured_and_dependency_declared():
    root = Path(__file__).resolve().parent.parent
    src_text = (root / "src" / "agents" / "async_file_save_agent.py").read_text(encoding="utf-8")
    assert 'MarkdownIt("commonmark", {"html": False})' in src_text

    req_agents = (root / "docker" / "requirements-agents.txt").read_text(encoding="utf-8")
    assert "markdown-it-py" in req_agents
