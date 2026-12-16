"""Tests for S5: login lockout, uniform errors, registration policy, IP rate limits, passlib required."""

import pytest
from freezegun import freeze_time

import src.database as db_mod
from src.auth_utils import (
    GENERIC_LOGIN_ERROR,
    LOCKOUT_ERROR,
    authenticate_user,
    extract_client_ip,
    register_user,
)
from src.database import User


def test_hash_password_raises_when_passlib_missing(monkeypatch):
    monkeypatch.setattr(db_mod, "HAS_PASSLIB", False)
    with pytest.raises(RuntimeError, match="passlib"):
        User.hash_password("SomeStrongPass123!")


def test_login_same_error_for_unknown_user_and_wrong_password():
    ok, _ = register_user("known_user", "ValidPass123!")
    assert ok is True

    u1, err_unknown = authenticate_user("nobody_here", "WrongPass123!")
    u2, err_wrong = authenticate_user("known_user", "WrongPass123!")
    assert u1 is None and u2 is None
    assert err_unknown == err_wrong == GENERIC_LOGIN_ERROR


def test_login_lockout_15_minutes_after_5_failures():
    ok, _ = register_user("lockme", "ValidPass123!")
    assert ok is True

    with freeze_time("2026-03-01 10:00:00") as frozen:
        for _ in range(5):
            u, err = authenticate_user("lockme", "BadPassword1!")
            assert u is None
            assert err == GENERIC_LOGIN_ERROR

        # Even with correct password, 6th attempt within 15 min is locked
        frozen.move_to("2026-03-01 10:14:00")
        u_locked, err_locked = authenticate_user("lockme", "ValidPass123!")
        assert u_locked is None
        assert err_locked == LOCKOUT_ERROR

        # After 15 minutes have elapsed, lockout clears
        frozen.move_to("2026-03-01 10:15:01")
        u_ok, err_ok = authenticate_user("lockme", "ValidPass123!")
        assert u_ok is not None
        assert u_ok["username"] == "lockme"
        assert err_ok is None


def test_registration_username_and_password_policy():
    # Username too short / invalid chars / too long
    assert register_user("ab", "ValidPass123!")[0] is False
    assert register_user("bad user!", "ValidPass123!")[0] is False
    assert register_user("a" * 31, "ValidPass123!")[0] is False
    # Password < 8 chars
    assert register_user("valid_user.1", "short7")[0] is False
    # Valid
    ok, _ = register_user("valid_user-1.name", "ValidPass123!")
    assert ok is True


def test_registration_rate_limit_by_ip_and_fail_open():
    with freeze_time("2026-04-01 12:00:00") as frozen:
        ip = extract_client_ip({"X-Forwarded-For": "203.0.113.5, 10.0.0.1"})
        assert ip == "203.0.113.5"

        assert register_user("user_one", "ValidPass123!", client_ip=ip)[0] is True
        assert register_user("user_two", "ValidPass123!", client_ip=ip)[0] is True
        assert register_user("user_three", "ValidPass123!", client_ip=ip)[0] is True

        # 4th within an hour blocked
        ok4, msg4 = register_user("user_four", "ValidPass123!", client_ip=ip)
        assert ok4 is False
        assert "rate limit" in msg4.lower()

        # Missing header fails open gracefully
        assert extract_client_ip({}) is None
        assert register_user("user_no_ip", "ValidPass123!", client_ip=None)[0] is True

        # After 1 hour, IP limit resets
        frozen.move_to("2026-04-01 13:00:01")
        assert register_user("user_five", "ValidPass123!", client_ip=ip)[0] is True
