"""Tests for C2: SHA-256 badge only rendered when a real checksum exists."""

from pathlib import Path

import streamlit_app


def test_format_checksum_badge_omitted_when_missing():
    assert streamlit_app.format_checksum_badge(None) == ""
    assert streamlit_app.format_checksum_badge("") == ""
    assert streamlit_app.format_checksum_badge("   ") == ""


def test_format_checksum_badge_renders_real_checksum():
    digest = "a1b2c3d4e5f678901234567890abcdef1234567890abcdef1234567890abcdef"
    badge = streamlit_app.format_checksum_badge(digest)
    assert "SHA-256: a1b2c3d4e5f6..." in badge
    assert "checksum-badge" in badge


def test_streamlit_source_has_no_verified_checksum_fallback():
    src_text = (Path(__file__).resolve().parent.parent / "streamlit_app.py").read_text(encoding="utf-8")
    assert "else 'Verified'" not in src_text
    assert 'else "Verified"' not in src_text
