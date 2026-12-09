import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from src.database import SessionLocal, UserSession

REMEMBER_ME_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_SESSION_TTL_SECONDS = 12 * 3600


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def hash_session_token(token: str) -> str:
    """Hash raw session token with SHA-256 before DB lookup/storage."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(
    user_id: int,
    remember_me: bool = True,
    ttl_seconds: Optional[int] = None,
) -> str:
    """Create a new expiring session storing SHA-256(token) and return raw token."""
    db = SessionLocal()
    try:
        raw_token = secrets.token_hex(32)
        token_hash = hash_session_token(raw_token)
        ttl = ttl_seconds if ttl_seconds is not None else (
            REMEMBER_ME_TTL_SECONDS if remember_me else DEFAULT_SESSION_TTL_SECONDS
        )
        now = _utcnow()
        expires_at = now + timedelta(seconds=ttl)
        session = UserSession(
            user_id=user_id,
            token=token_hash,
            created_at=now,
            expires_at=expires_at,
        )
        db.add(session)
        db.commit()
        return raw_token
    finally:
        db.close()


def verify_session(token: str) -> Optional[Dict[str, Any]]:
    """Verify raw session token against hashed DB record and expiration timestamp."""
    if not token:
        return None
    db = SessionLocal()
    try:
        token_hash = hash_session_token(token)
        session = db.query(UserSession).filter(UserSession.token == token_hash).first()
        if not session:
            return None

        expires_at = _as_utc(session.expires_at)
        if expires_at is None or expires_at <= _utcnow():
            db.delete(session)
            db.commit()
            return None

        return {"id": session.user.id, "username": session.user.username}
    finally:
        db.close()


def delete_session(token: str) -> None:
    """Delete session matching the raw token from the database."""
    if not token:
        return
    db = SessionLocal()
    try:
        token_hash = hash_session_token(token)
        session = db.query(UserSession).filter(UserSession.token == token_hash).first()
        if session:
            db.delete(session)
            db.commit()
    finally:
        db.close()
