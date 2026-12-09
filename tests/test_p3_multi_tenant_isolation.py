"""Part 3: Multi-tenant isolation tests for report listing, reading, and deletion."""

import pytest

from src.database import SessionLocal, Report, User
import streamlit_app


def _seed_two_users_with_reports(tmp_path):
    reports_root = tmp_path / "output" / "reports"
    dir_a = reports_root / "1"
    dir_b = reports_root / "2"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)

    file_a = dir_a / "research_report_20260101_000001_a.md"
    file_a.write_text("# User A Secret Report", encoding="utf-8")

    file_b = dir_b / "research_report_20260101_000002_b.md"
    file_b.write_text("# User B Secret Report", encoding="utf-8")
    file_b.with_suffix(".html").write_text("<html>User B</html>", encoding="utf-8")
    file_b.with_suffix(".meta.json").write_text('{"query": "User B query"}', encoding="utf-8")

    db = SessionLocal()
    ua = User(id=1, username="user_a", password_hash=User.hash_password("PasswordA123!"))
    ub = User(id=2, username="user_b", password_hash=User.hash_password("PasswordB123!"))
    db.add_all([ua, ub])
    db.flush()

    ra = Report(user_id=1, file_path=str(file_a), query="User A query")
    rb = Report(user_id=2, file_path=str(file_b), query="User B query")
    db.add_all([ra, rb])
    db.commit()
    db.refresh(ra)
    db.refresh(rb)
    ra_id, rb_id = ra.id, rb.id
    db.close()

    return reports_root, (ra_id, file_a), (rb_id, file_b)


def test_user_a_cannot_list_read_or_delete_user_b_reports(tmp_path, monkeypatch, temp_db):
    monkeypatch.chdir(tmp_path)
    reports_root, (ra_id, file_a), (rb_id, file_b) = _seed_two_users_with_reports(tmp_path)
    monkeypatch.setattr(streamlit_app, "REPORTS_DIR", reports_root)

    # 1. Disk listing & DB listing are strictly isolated
    disk_a = streamlit_app.list_reports(1)
    assert [p.name for p in disk_a] == [file_a.name]

    db_a = streamlit_app.list_user_reports_from_db(1)
    assert len(db_a) == 1
    assert db_a[0][0] == ra_id

    # 2. User A cannot read User B's report file (direct or via ../)
    with pytest.raises(PermissionError):
        streamlit_app.read_report(file_b, user_id=1, reports_dir=reports_root)

    traversal_to_b = reports_root / "1" / ".." / "2" / file_b.name
    with pytest.raises(PermissionError):
        streamlit_app.read_report(traversal_to_b, user_id=1, reports_dir=reports_root)

    # 3. User A cannot delete User B's report (neither DB row nor files on disk)
    deleted = streamlit_app.delete_report(
        report_id=rb_id,
        file_path=str(file_b),
        user_id=1,
        reports_dir=reports_root,
    )
    assert deleted is False
    assert file_b.exists()
    assert file_b.with_suffix(".html").exists()
    assert file_b.with_suffix(".meta.json").exists()

    db = SessionLocal()
    assert db.query(Report).filter(Report.id == rb_id).first() is not None
    db.close()

    # 4. User B CAN read and delete their own report
    assert "User B Secret Report" in streamlit_app.read_report(file_b, user_id=2, reports_dir=reports_root)
    assert streamlit_app.delete_report(rb_id, str(file_b), user_id=2, reports_dir=reports_root) is True
    assert not file_b.exists()
    assert not file_b.with_suffix(".html").exists()
    assert not file_b.with_suffix(".meta.json").exists()
