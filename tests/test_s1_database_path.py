"""Tests for S1: DB path resolution, legacy migration, and untracked output/."""

import sqlite3
import subprocess

from src.database import get_sqlite_path, migrate_legacy_db_if_needed


def test_get_sqlite_path_derives_from_database_url(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "sentinelarc.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{target}")
    resolved = get_sqlite_path()
    assert resolved == str(target)
    assert target.parent.exists()


def test_migrate_legacy_db_copies_once_and_preserves_existing(tmp_path, caplog):
    legacy = tmp_path / "output" / "sentinelarc.db"
    legacy.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(legacy))
    conn.execute("CREATE TABLE legacy_marker (val TEXT)")
    conn.execute("INSERT INTO legacy_marker VALUES ('preserved')")
    conn.commit()
    conn.close()

    target = tmp_path / "data" / "sentinelarc.db"

    with caplog.at_level("INFO"):
        copied = migrate_legacy_db_if_needed(target_path=str(target), legacy_paths=[str(legacy)])
    assert copied is True
    assert target.exists()
    assert "Migrated legacy SQLite database" in caplog.text

    # Verify contents were copied
    dst = sqlite3.connect(str(target))
    val = dst.execute("SELECT val FROM legacy_marker").fetchone()[0]
    dst.close()
    assert val == "preserved"

    # Mutate target and confirm second call does NOT overwrite it
    dst = sqlite3.connect(str(target))
    dst.execute("UPDATE legacy_marker SET val = 'updated'")
    dst.commit()
    dst.close()

    copied_again = migrate_legacy_db_if_needed(target_path=str(target), legacy_paths=[str(legacy)])
    assert copied_again is False
    dst = sqlite3.connect(str(target))
    val2 = dst.execute("SELECT val FROM legacy_marker").fetchone()[0]
    dst.close()
    assert val2 == "updated"


def test_output_db_and_reports_not_tracked_in_git():
    res = subprocess.run(
        ["git", "ls-files", "output/"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == ""
