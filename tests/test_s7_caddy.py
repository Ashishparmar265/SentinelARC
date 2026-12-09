"""Tests for S7: Caddy security headers and Streamlit reverse proxy."""

from pathlib import Path


def test_caddyfile_security_headers():
    caddyfile = (Path(__file__).resolve().parent.parent / "Caddyfile").read_text(encoding="utf-8")
    assert "Strict-Transport-Security" in caddyfile
    assert "X-Content-Type-Options" in caddyfile
    assert "nosniff" in caddyfile
    assert "Referrer-Policy" in caddyfile
    assert "no-referrer" in caddyfile
    assert "X-Frame-Options" in caddyfile
    assert "DENY" in caddyfile
    assert "reverse_proxy synapse-streamlit:8501" in caddyfile
