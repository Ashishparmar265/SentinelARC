"""Part 3: Filesystem server security tests across every /tools/* endpoint."""

import os
from fastapi.testclient import TestClient

from src.mcp_servers.fastapi_filesystem_server import create_filesystem_app


def _setup_fs_sandbox(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    # Symlink inside allowed pointing to outside file and outside directory
    symlink_file = allowed / "link_to_secret.txt"
    os.symlink(outside_file, symlink_file)

    symlink_dir = allowed / "link_to_outside_dir"
    os.symlink(outside, symlink_dir)

    monkeypatch.setenv("ALLOWED_ROOTS", str(allowed))
    app = create_filesystem_app()
    client = TestClient(app)
    return client, allowed, outside, outside_file, symlink_file, symlink_dir


def test_filesystem_rejects_traversal_absolute_and_symlinks_on_all_endpoints(tmp_path, monkeypatch):
    client, allowed, outside, outside_file, symlink_file, symlink_dir = _setup_fs_sandbox(tmp_path, monkeypatch)

    traversal_file = str(allowed / ".." / "outside" / "secret.txt")
    traversal_dir = str(allowed / ".." / "outside")
    abs_file = str(outside_file)
    abs_dir = str(outside)
    sym_file = str(symlink_file)
    sym_nested = str(symlink_dir / "secret.txt")
    sym_dir = str(symlink_dir)

    # 1. /tools/save_file
    for bad in (traversal_file, abs_file, sym_file, sym_nested):
        r = client.post("/tools/save_file", json={"file_path": bad, "content": "pwned"})
        assert r.status_code == 403, f"save_file allowed {bad}"

    # 2. /tools/read_file
    for bad in (traversal_file, abs_file, sym_file, sym_nested):
        r = client.post("/tools/read_file", json={"file_path": bad})
        assert r.status_code == 403, f"read_file allowed {bad}"

    # 3. /tools/list_directory
    for bad_dir in (traversal_dir, abs_dir, sym_dir):
        r = client.post("/tools/list_directory", json={"directory_path": bad_dir})
        assert r.status_code == 403, f"list_directory allowed {bad_dir}"

    # Listing allowed dir itself must NOT expose escaping symlinks
    ok_list = client.post("/tools/list_directory", json={"directory_path": str(allowed), "recursive": True})
    assert ok_list.status_code == 200
    names = [item["name"] for item in ok_list.json()["items"]]
    assert "link_to_secret.txt" not in names
    assert "link_to_outside_dir" not in names

    # 4. /tools/get_file_info
    for bad in (traversal_file, abs_file, sym_file, sym_nested):
        r = client.post("/tools/get_file_info", json={"file_path": bad})
        assert r.status_code == 403, f"get_file_info allowed {bad}"

    # 5. /tools/delete_file
    for bad in (traversal_file, abs_file, sym_file, sym_nested):
        r = client.post("/tools/delete_file", json={"file_path": bad})
        assert r.status_code == 403, f"delete_file allowed {bad}"
    assert outside_file.exists()

    # 6. /tools/validate_path
    for bad in (traversal_file, abs_file, sym_file, sym_nested, sym_dir):
        r = client.post("/tools/validate_path", json={"path": bad})
        assert r.status_code == 200
        assert r.json()["is_allowed"] is False, f"validate_path allowed {bad}"
