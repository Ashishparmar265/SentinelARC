"""
Shared test fixtures and fake infrastructure for SentinelARC unit/state-machine tests.

Provides:
- Per-test isolated SQLite DB via DATABASE_URL (`temp_db`, autouse)
- FakeMessageBus recording ACPMessages instead of RabbitMQ (`FakeMessageBus`, `fake_bus`)
- Mocked Groq sync & async clients (`mock_groq`)
- Mocked outbound HTTP responses for scholarly APIs & PDF URLs (`mock_http`)
- Network safety guard blocking external TCP sockets (`block_external_network`, autouse)
"""

import inspect
import io
import ipaddress
import os
import re
import socket
import sys
import tempfile
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import responses

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Bootstrap DATABASE_URL before importing src.database so collection never touches production DB
_BOOTSTRAP_DB = os.path.join(tempfile.gettempdir(), f"sentinelarc_test_bootstrap_{os.getpid()}.db")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_BOOTSTRAP_DB}")

import src.database as db_mod
from src.protocols.acp_schema import ACPMessage, ACPMsgType


def make_sample_pdf_bytes(
    text: str = "Empirical evaluation achieves 95.4% accuracy on standard benchmarks. " * 12,
) -> bytes:
    """Build a minimal valid in-memory PDF containing extractable text via reportlab."""
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.setFont("Helvetica", 10)
    y = 740
    # Split into readable lines so pypdf extracts plenty of text (>200 chars)
    words = text.split()
    line = ""
    for w in words:
        candidate = f"{line} {w}".strip()
        if len(candidate) > 75:
            c.drawString(40, y, line)
            y -= 14
            line = w
            if y < 60:
                c.showPage()
                c.setFont("Helvetica", 10)
                y = 740
        else:
            line = candidate
    if line:
        c.drawString(40, y, line)
    c.save()
    return buf.getvalue()


class FakeMessageBus:
    """
    In-memory stand-in for RabbitMQBus that records all published ACPMessages
    and optionally dispatches them to subscribed agent callbacks.
    """

    def __init__(self, auto_dispatch: bool = False):
        self.is_connected: bool = True
        self.auto_dispatch: bool = auto_dispatch
        self.messages: list[ACPMessage] = []
        self._queue: deque[ACPMessage] = deque()
        self.agent_subscribers: dict[str, Callable] = {}
        self.topic_subscribers: dict[str, set[Callable]] = {}

    @property
    def sent_messages(self) -> list[ACPMessage]:
        return self.messages

    async def connect(self) -> bool:
        self.is_connected = True
        return True

    async def disconnect(self):
        self.is_connected = False

    async def subscribe_agent(self, agent_id: str, callback: Callable):
        self.agent_subscribers[agent_id] = callback

    async def unsubscribe_agent(self, agent_id: str):
        self.agent_subscribers.pop(agent_id, None)

    async def subscribe_topic(self, topic: str, callback: Callable, subscriber_id: str | None = None):
        self.topic_subscribers.setdefault(topic, set()).add(callback)

    async def unsubscribe_topic(self, topic: str, callback: Callable | None = None, subscriber_id: str | None = None):
        if topic in self.topic_subscribers and callback is not None:
            self.topic_subscribers[topic].discard(callback)

    async def publish_message(self, message: ACPMessage):
        if not self.is_connected:
            raise RuntimeError("FakeMessageBus is disconnected")
        self.messages.append(message)
        self._queue.append(message)
        if self.auto_dispatch:
            await self.drain()

    async def dispatch(self, message: ACPMessage):
        if message.receiver_id and message.receiver_id in self.agent_subscribers:
            cb = self.agent_subscribers[message.receiver_id]
            if inspect.iscoroutinefunction(cb):
                await cb(message)
            else:
                cb(message)
        elif message.topic and message.topic in self.topic_subscribers:
            for cb in list(self.topic_subscribers[message.topic]):
                if inspect.iscoroutinefunction(cb):
                    await cb(message)
                else:
                    cb(message)

    async def drain(self, max_steps: int = 200):
        steps = 0
        while self._queue and steps < max_steps:
            msg = self._queue.popleft()
            await self.dispatch(msg)
            steps += 1

    def messages_to(self, receiver_id: str) -> list[ACPMessage]:
        return [m for m in self.messages if m.receiver_id == receiver_id]

    def messages_of_type(self, msg_type: ACPMsgType) -> list[ACPMessage]:
        return [m for m in self.messages if m.msg_type == msg_type]

    def clear(self):
        self.messages.clear()
        self._queue.clear()


@pytest.fixture
def fake_bus() -> FakeMessageBus:
    """Return a clean FakeMessageBus instance."""
    return FakeMessageBus()


@pytest.fixture(autouse=True)
def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Create an isolated temporary SQLite database per test via DATABASE_URL
    and rebind SQLAlchemy engine/SessionLocal across database & session modules.
    """
    db_path = tmp_path / "test_sentinelarc.db"
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    new_engine = db_mod.build_engine(db_url)  # same WAL/busy_timeout setup as production
    orig_engine = db_mod.engine

    monkeypatch.setattr(db_mod, "DATABASE_URL", db_url)
    monkeypatch.setattr(db_mod, "engine", new_engine)
    # Reconfigure the shared sessionmaker in-place so all existing imports
    # (`from src.database import SessionLocal`) immediately bind to the temp DB.
    db_mod.SessionLocal.configure(bind=new_engine)

    db_mod.init_db()
    yield db_path
    db_mod.SessionLocal.configure(bind=orig_engine)
    new_engine.dispose()


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch: pytest.MonkeyPatch):
    """Prevent any test from accidentally making outbound TCP connections."""
    orig_connect = socket.socket.connect

    def _guarded_connect(self, address):
        # Allow Unix domain sockets and local loopback only
        if self.family == socket.AF_UNIX:
            return orig_connect(self, address)
        host = address[0] if isinstance(address, tuple) and address else None
        if host in ("127.0.0.1", "::1", "localhost"):
            return orig_connect(self, address)
        raise RuntimeError(f"Outbound network connection blocked in test: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)

    # SSRF guards resolve hostnames before fetching. Resolve offline so tests never depend on real DNS:
    # loopback names stay loopback, every other hostname maps to one fixed public address.
    orig_getaddrinfo = socket.getaddrinfo

    def _offline_getaddrinfo(host, port, *args, **kwargs):
        if host in (None, "localhost", "127.0.0.1", "::1") or (isinstance(host, str) and host.endswith(".localhost")):
            return orig_getaddrinfo(host, port, *args, **kwargs)
        try:
            ipaddress.ip_address(host)
            return orig_getaddrinfo(host, port, *args, **kwargs)
        except (TypeError, ValueError):
            pass
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _offline_getaddrinfo)


class MockGroqController:
    """Controller for sync Groq and AsyncGroq mocks."""

    def __init__(self, default_text: str):
        self.default_text = default_text
        self.responses_queue: deque[Any] = deque()
        self.error: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def set_response(self, text: str):
        self.default_text = text
        self.error = None

    def queue_responses(self, items: list[Any]):
        self.responses_queue = deque(items)

    def set_error(self, exc: Exception):
        self.error = exc

    def _next_completion(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        if self.responses_queue:
            nxt = self.responses_queue.popleft()
            if isinstance(nxt, Exception):
                raise nxt
            content = nxt
        else:
            content = self.default_text
        msg = MagicMock()
        msg.content = content
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        return resp


@pytest.fixture
def mock_groq(monkeypatch: pytest.MonkeyPatch) -> MockGroqController:
    """Mock both groq.Groq and groq.AsyncGroq so no live Groq API calls occur."""
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_mock_key")
    default_nli = (
        "NLI_VERDICT: ENTAILMENT\n"
        "NLI_CONFIDENCE: 0.90\n"
        "NUMERICAL_MATCH: True\n"
        "GROUNDING_QUOTE: Empirical evaluation achieves 95.4% accuracy.\n"
        "REASONING: Directly supported by premise."
    )
    controller = MockGroqController(default_nli)

    class _SyncCompletions:
        def create(self, **kwargs):
            return controller._next_completion(**kwargs)

    class _AsyncCompletions:
        async def create(self, **kwargs):
            return controller._next_completion(**kwargs)

    class _FakeSyncGroq:
        def __init__(self, *args, **kwargs):
            self.chat = MagicMock()
            self.chat.completions = _SyncCompletions()

    class _FakeAsyncGroq:
        def __init__(self, *args, **kwargs):
            self.chat = MagicMock()
            self.chat.completions = _AsyncCompletions()

    import groq
    import groq.resources.chat.completions as groq_completions

    def _sync_create(self, *args, **kwargs):
        return controller._next_completion(**kwargs)

    async def _async_create(self, *args, **kwargs):
        return controller._next_completion(**kwargs)

    monkeypatch.setattr(groq_completions.Completions, "create", _sync_create)
    monkeypatch.setattr(groq_completions.AsyncCompletions, "create", _async_create)
    monkeypatch.setattr(groq, "Groq", _FakeSyncGroq)
    monkeypatch.setattr(groq, "AsyncGroq", _FakeAsyncGroq)

    for mod_name in (
        "src.agents.async_search_agent",
        "src.agents.async_fact_checker_agent",
        "src.agents.async_synthesis_agent",
    ):
        if mod_name in sys.modules:
            mod = sys.modules[mod_name]
            if hasattr(mod, "Groq"):
                monkeypatch.setattr(mod, "Groq", _FakeSyncGroq)
            if hasattr(mod, "AsyncGroq"):
                monkeypatch.setattr(mod, "AsyncGroq", _FakeAsyncGroq)

    return controller


@pytest.fixture
def mock_http():
    """
    Mock all outbound academic HTTP APIs and PDF URLs using `responses`.
    Covers OpenAlex, Semantic Scholar, arXiv, PubMed, Crossref, Unpaywall, CORE, and PDF URLs.
    """
    pdf_bytes = make_sample_pdf_bytes()

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        # OpenAlex Works & Citation Expansion
        rsps.add(
            responses.GET,
            re.compile(r"https://api\.openalex\.org/works.*"),
            json={
                "results": [
                    {
                        "id": "https://openalex.org/W1234567890",
                        "title": "Foundational Study on Empirical Evaluation",
                        "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
                        "publication_year": 2024,
                        "cited_by_count": 120,
                        "doi": "https://doi.org/10.1000/test.doi.1",
                        "open_access": {"oa_url": "https://example.org/paper1.pdf"},
                        "abstract_inverted_index": {
                            "Empirical": [0],
                            "evaluation": [1],
                            "achieves": [2],
                            "95.4%": [3],
                            "accuracy": [4],
                            "on": [5],
                            "benchmarks.": [6],
                        },
                    }
                ]
            },
            status=200,
        )

        # Semantic Scholar
        rsps.add(
            responses.GET,
            re.compile(r"https://api\.semanticscholar\.org/graph/v1/paper/search.*"),
            json={
                "data": [
                    {
                        "paperId": "s2_paper_1",
                        "title": "Semantic Scholar Benchmark Paper",
                        "authors": [{"name": "Alan Turing"}],
                        "year": 2024,
                        "abstract": "This study demonstrates strong benchmark results across multiple datasets.",
                        "citationCount": 42,
                        "url": "https://www.semanticscholar.org/paper/s2_paper_1",
                        "openAccessPdf": {"url": "https://example.org/s2_paper.pdf"},
                    }
                ]
            },
            status=200,
        )

        # arXiv Atom feed
        arxiv_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>http://arxiv.org/abs/2401.00001</id>
            <published>2024-01-15T00:00:00Z</published>
            <title>ArXiv Preprint on Neural Architectures</title>
            <summary>We propose an architecture achieving 92.1% accuracy on held-out test sets.</summary>
            <author><name>Grace Hopper</name></author>
            <link title="pdf" href="https://arxiv.org/pdf/2401.00001.pdf" rel="related" type="application/pdf"/>
          </entry>
        </feed>"""
        rsps.add(
            responses.GET,
            re.compile(r"https?://export\.arxiv\.org/api/query.*"),
            body=arxiv_xml,
            content_type="application/atom+xml",
            status=200,
        )

        # PubMed esearch & esummary
        rsps.add(
            responses.GET,
            re.compile(r"https://eutils\.ncbi\.nlm\.nih\.gov/entrez/eutils/esearch\.fcgi.*"),
            json={"esearchresult": {"idlist": ["12345678"]}},
            status=200,
        )
        rsps.add(
            responses.GET,
            re.compile(r"https://eutils\.ncbi\.nlm\.nih\.gov/entrez/eutils/esummary\.fcgi.*"),
            json={
                "result": {
                    "12345678": {
                        "title": "Biomedical Verification Study",
                        "authors": [{"name": "Rosalind Franklin"}],
                        "pubdate": "2024 Jan",
                    }
                }
            },
            status=200,
        )

        # Crossref DOI verification
        rsps.add(
            responses.GET,
            re.compile(r"https://api\.crossref\.org/works/.*"),
            json={
                "message": {
                    "title": ["Foundational Study on Empirical Evaluation"],
                    "author": [{"given": "Ada", "family": "Lovelace"}],
                    "issued": {"date-parts": [[2024]]},
                    "is-referenced-by-count": 120,
                    "URL": "https://doi.org/10.1000/test.doi.1",
                }
            },
            status=200,
        )

        # Unpaywall OA lookup
        rsps.add(
            responses.GET,
            re.compile(r"https://api\.unpaywall\.org/v2/.*"),
            json={
                "is_oa": True,
                "best_oa_location": {"url_for_pdf": "https://example.org/unpaywall.pdf"},
            },
            status=200,
        )

        # CORE OA search
        rsps.add(
            responses.GET,
            re.compile(r"https://api\.core\.ac\.uk/v3/search/works.*"),
            json={
                "results": [
                    {
                        "downloadUrl": "https://example.org/core_paper.pdf",
                        "abstract": "CORE full-text open access abstract describing verified experiments.",
                    }
                ]
            },
            status=200,
        )

        # PDF URLs
        rsps.add(
            responses.GET,
            re.compile(r"https?://.*\.pdf(\?.*)?$"),
            body=pdf_bytes,
            content_type="application/pdf",
            headers={"Content-Length": str(len(pdf_bytes))},
            status=200,
        )

        yield rsps
