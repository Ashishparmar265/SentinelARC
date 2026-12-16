"""Smoke tests for T0 test infrastructure fixtures."""

import os
import socket

import pytest
import requests
from groq import AsyncGroq, Groq

from src.database import SessionLocal, User
from src.protocols.acp_schema import ACPMessage, ACPMsgType


def test_temp_db_isolation(temp_db):
    assert os.environ["DATABASE_URL"] == f"sqlite:///{temp_db}"
    db = SessionLocal()
    assert db.query(User).count() == 0
    db.close()


async def test_fake_message_bus_records_messages(fake_bus):
    msg = ACPMessage(
        sender_id="orchestrator",
        receiver_id="search_agent",
        msg_type=ACPMsgType.TASK_ASSIGN,
        payload={"task_type": "web_search", "task_data": {"query": "test"}},
    )
    await fake_bus.publish_message(msg)
    assert len(fake_bus.messages) == 1
    assert fake_bus.messages[0].receiver_id == "search_agent"


async def test_mock_groq_sync_and_async(mock_groq):
    mock_groq.set_response("mocked reply")
    sync_client = Groq(api_key="test")
    r1 = sync_client.chat.completions.create(model="test", messages=[{"role": "user", "content": "hi"}])
    assert r1.choices[0].message.content == "mocked reply"

    async_client = AsyncGroq(api_key="test")
    r2 = await async_client.chat.completions.create(model="test", messages=[{"role": "user", "content": "hi"}])
    assert r2.choices[0].message.content == "mocked reply"


def test_mock_http_scholarly_endpoints(mock_http):
    r_oa = requests.get("https://api.openalex.org/works", params={"search": "test"}, timeout=2)
    assert r_oa.status_code == 200
    assert len(r_oa.json()["results"]) == 1

    r_s2 = requests.get("https://api.semanticscholar.org/graph/v1/paper/search", params={"query": "test"}, timeout=2)
    assert r_s2.status_code == 200

    r_arxiv = requests.get("http://export.arxiv.org/api/query", params={"search_query": "all:test"}, timeout=2)
    assert r_arxiv.status_code == 200

    r_pm = requests.get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", timeout=2)
    assert r_pm.status_code == 200

    r_cr = requests.get("https://api.crossref.org/works/10.1000/test.doi.1", timeout=2)
    assert r_cr.status_code == 200

    r_up = requests.get("https://api.unpaywall.org/v2/10.1000/test.doi.1", timeout=2)
    assert r_up.status_code == 200

    r_core = requests.get("https://api.core.ac.uk/v3/search/works", timeout=2)
    assert r_core.status_code == 200

    r_pdf = requests.get("https://arxiv.org/pdf/2401.00001.pdf", timeout=2)
    assert r_pdf.status_code == 200
    assert r_pdf.content.startswith(b"%PDF")


def test_external_network_blocked():
    with pytest.raises(RuntimeError, match="Outbound network connection blocked"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.connect(("1.1.1.1", 80))
        finally:
            s.close()
