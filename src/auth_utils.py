"""Authentication, lockout, password policy, and registration rate-limiting helpers."""

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

from src.database import LoginAttempt, RegistrationAttempt, SessionLocal, User

GENERIC_LOGIN_ERROR = "Invalid username or password."
LOCKOUT_ERROR = "Account temporarily locked due to too many failed login attempts. Try again in 15 minutes."
LOGIN_MAX_FAILURES = 5
LOGIN_LOCKOUT_WINDOW = timedelta(minutes=15)
REG_MAX_PER_HOUR = 3
REG_RATE_WINDOW = timedelta(hours=1)
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
MIN_PASSWORD_LENGTH = 8


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def is_username_locked(db, username: str, now: Optional[datetime] = None) -> bool:
    """Return True if username has >= 5 failed login attempts in the last 15 minutes."""
    now = now or _utcnow()
    cutoff = now - LOGIN_LOCKOUT_WINDOW
    attempts = (
        db.query(LoginAttempt)
        .filter(LoginAttempt.username == username, LoginAttempt.attempted_at >= cutoff)
        .order_by(LoginAttempt.attempted_at.desc(), LoginAttempt.id.desc())
        .all()
    )
    failures = 0
    for att in attempts:
        if att.success:
            break
        failures += 1
        if failures >= LOGIN_MAX_FAILURES:
            return True
    return False


def authenticate_user(username: str, password: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Authenticate username/password with 15-minute lockout after 5 failed attempts.
    Returns identical error message for unknown user and wrong password.
    """
    username = (username or "").strip()
    if not username or not password:
        return None, "Please enter both username and password."

    db = SessionLocal()
    try:
        now = _utcnow()
        if is_username_locked(db, username, now=now):
            return None, LOCKOUT_ERROR

        user = db.query(User).filter(User.username == username).first()
        if user and user.verify_password(password):
            db.add(LoginAttempt(username=username, success=True, attempted_at=now))
            db.commit()
            return {"id": user.id, "username": user.username}, None

        db.add(LoginAttempt(username=username, success=False, attempted_at=now))
        db.commit()
        return None, GENERIC_LOGIN_ERROR
    finally:
        db.close()


def validate_registration_input(username: str, password: str) -> Optional[str]:
    """Validate username format and minimum password length."""
    if not USERNAME_PATTERN.fullmatch(username or ""):
        return "Username must be 3-30 characters and match [A-Za-z0-9_.-]."
    if len(password or "") < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
    return None


def extract_client_ip(headers: Optional[Mapping[str, str]]) -> Optional[str]:
    """Extract client IP from X-Forwarded-For header (case-insensitive), or None if missing."""
    if not headers:
        return None
    for k, v in headers.items():
        if str(k).lower() == "x-forwarded-for" and v:
            first = str(v).split(",")[0].strip()
            return first or None
    return None


def register_user(
    username: str,
    password: str,
    client_ip: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Register a new user enforcing username regex, password length >= 8,
    and max 3 registrations per client IP per hour (failing open if IP missing).
    """
    username = (username or "").strip()
    validation_err = validate_registration_input(username, password)
    if validation_err:
        return False, validation_err

    db = SessionLocal()
    try:
        now = _utcnow()
        if client_ip:
            cutoff = now - REG_RATE_WINDOW
            recent_count = (
                db.query(RegistrationAttempt)
                .filter(
                    RegistrationAttempt.ip_address == client_ip,
                    RegistrationAttempt.attempted_at >= cutoff,
                )
                .count()
            )
            if recent_count >= REG_MAX_PER_HOUR:
                return False, "Registration rate limit exceeded. Please try again later."

        existing = db.query(User).filter(User.username == username).first()
        if existing:
            return False, "Username already taken. Please choose another."

        new_user = User(
            username=username,
            password_hash=User.hash_password(password),
        )
        db.add(new_user)
        if client_ip:
            db.add(RegistrationAttempt(ip_address=client_ip, attempted_at=now))
        db.commit()
        return True, "Account created successfully! Please sign in."
    finally:
        db.close()
