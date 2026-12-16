"""Tests for S4: cookie sessions, SHA-256 token hashing, TTL expiry, and one-time purge."""

import hashlib
import sqlite3
from pathlib import Path

from freezegun import freeze_time
from sqlalchemy import create_engine, text

import src.database as db_mod
import streamlit_app
from src.database import SessionLocal, User, UserSession, init_db
from src.session_utils import create_session, delete_session, verify_session


def _create_user(username: str = "alice") -> int:
    db = SessionLocal()
    u = User(username=username, password_hash=User.hash_password("StrongPass123!"))
    db.add(u)
    db.commit()
    db.refresh(u)
    uid = u.id
    db.close()
    return uid


def test_session_token_stored_hashed():
    uid = _create_user("alice")
    raw_token = create_session(uid, remember_me=True)

    db = SessionLocal()
    row = db.query(UserSession).filter(UserSession.user_id == uid).first()
    assert row is not None
    assert row.token != raw_token
    assert row.token == hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    db.close()

    info = verify_session(raw_token)
    assert info == {"id": uid, "username": "alice"}


def test_session_expiry_remember_me_7_days_vs_12_hours():
    uid = _create_user("bob")

    with freeze_time("2026-01-01 00:00:00") as frozen:
        short_tok = create_session(uid, remember_me=False)
        long_tok = create_session(uid, remember_me=True)

        frozen.move_to("2026-01-01 11:59:00")
        assert verify_session(short_tok) is not None
        assert verify_session(long_tok) is not None

        # After 12h, short session expires and is deleted; 7-day session remains valid
        frozen.move_to("2026-01-01 12:00:01")
        assert verify_session(short_tok) is None
        db = SessionLocal()
        assert db.query(UserSession).filter(UserSession.user_id == uid).count() == 1
        db.close()
        assert verify_session(long_tok) is not None

        # After 7 days, long session expires and is deleted
        frozen.move_to("2026-01-08 00:00:01")
        assert verify_session(long_tok) is None
        db = SessionLocal()
        assert db.query(UserSession).filter(UserSession.user_id == uid).count() == 0
        db.close()


def test_delete_session_removes_token():
    uid = _create_user("charlie")
    tok = create_session(uid)
    assert verify_session(tok) is not None
    delete_session(tok)
    assert verify_session(tok) is None


def test_one_time_session_purge_and_schema_migration(tmp_path, monkeypatch):
    legacy_db = tmp_path / "legacy_sessions.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(50), "
        "password_hash VARCHAR(255), created_at DATETIME)"
    )
    conn.execute("INSERT INTO users (id, username, password_hash) VALUES (1, 'legacy', 'hash')")
    conn.execute(
        "CREATE TABLE user_sessions (id INTEGER PRIMARY KEY, user_id INTEGER, token VARCHAR(255), created_at DATETIME)"
    )
    conn.execute("INSERT INTO user_sessions (id, user_id, token) VALUES (1, 1, 'leaked_plaintext_token')")
    conn.execute(
        "CREATE TABLE reports (id INTEGER PRIMARY KEY, user_id INTEGER, "
        "file_path VARCHAR(500), query TEXT, created_at DATETIME)"
    )
    conn.commit()
    conn.close()

    db_url = f"sqlite:///{legacy_db}"
    new_engine = create_engine(db_url, connect_args={"check_same_thread": False})
    orig_engine = db_mod.engine
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(db_mod, "DATABASE_URL", db_url)
    monkeypatch.setattr(db_mod, "engine", new_engine)
    db_mod.SessionLocal.configure(bind=new_engine)

    try:
        init_db()
        with new_engine.connect() as c:
            cols = {r[1] for r in c.execute(text("PRAGMA table_info(user_sessions)")).fetchall()}
            assert "expires_at" in cols
            count = c.execute(text("SELECT COUNT(*) FROM user_sessions")).fetchone()[0]
            assert count == 0
            mig = c.execute(text("SELECT name FROM schema_migrations")).fetchall()
            assert len(mig) == 1

        # Create a new hashed session and verify second init_db() does NOT wipe it
        tok = create_session(1, remember_me=True)
        init_db()
        assert verify_session(tok) is not None
    finally:
        db_mod.SessionLocal.configure(bind=orig_engine)
        new_engine.dispose()


def test_cookie_html_security_flags_and_no_session_query_params():
    set_html = streamlit_app.build_set_session_cookie_html("tok123", 3600)
    assert "Secure" in set_html
    assert "SameSite=Strict" in set_html
    assert "Max-Age=3600" in set_html

    clear_html = streamlit_app.build_clear_session_cookie_html()
    assert "Secure" in clear_html
    assert "SameSite=Strict" in clear_html
    assert "Max-Age=0" in clear_html

    src_text = Path(__file__).resolve().parent.parent.joinpath("streamlit_app.py").read_text(encoding="utf-8")
    assert 'query_params["session"]' not in src_text
    assert 'query_params.get("session")' not in src_text
