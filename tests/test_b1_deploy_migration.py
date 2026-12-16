"""Tests for B1: deploy.yml copies legacy output/sentinelarc.db to data/ before git reset --hard."""

import sqlite3
import subprocess
from pathlib import Path

import yaml


def _get_deploy_script() -> str:
    wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    return wf["jobs"]["deploy-to-oracle-cloud"]["steps"][0]["with"]["script"]


def test_deploy_yml_copies_legacy_db_before_git_reset_and_keeps_backups():
    script = _get_deploy_script()
    assert "mkdir -p data && cp output/sentinelarc.db data/sentinelarc.db" in script
    assert "backups/sentinelarc_" in script
    assert "backups/legacy_output_sentinelarc_" in script

    copy_idx = script.index("cp output/sentinelarc.db data/sentinelarc.db")
    reset_idx = script.index("git reset --hard")
    assert copy_idx < reset_idx


def test_deploy_pre_reset_shell_migrates_and_preserves_existing_data(tmp_path):
    script = _get_deploy_script()
    # Isolate the pre-reset backup/migration section up to git fetch
    pre_reset_lines = []
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("cd /home/opc/SentinelARC"):
            continue
        if stripped.startswith("git fetch"):
            break
        pre_reset_lines.append(stripped)
    pre_reset_script = "\n".join(pre_reset_lines)

    # Case 1: data/sentinelarc.db missing, output/sentinelarc.db exists
    (tmp_path / "output").mkdir()
    conn = sqlite3.connect(str(tmp_path / "output" / "sentinelarc.db"))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('from_output')")
    conn.commit()
    conn.close()

    res = subprocess.run(["bash", "-eu", "-c", pre_reset_script], cwd=tmp_path, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "data" / "sentinelarc.db").exists()
    assert list((tmp_path / "backups").glob("legacy_output_sentinelarc_*.db"))

    c_dst = sqlite3.connect(str(tmp_path / "data" / "sentinelarc.db"))
    assert c_dst.execute("SELECT x FROM t").fetchone()[0] == "from_output"
    c_dst.close()

    # Case 2: data/sentinelarc.db already exists -> must NOT be overwritten by output/sentinelarc.db
    c_dst = sqlite3.connect(str(tmp_path / "data" / "sentinelarc.db"))
    c_dst.execute("UPDATE t SET x = 'live_data'")
    c_dst.commit()
    c_dst.close()

    res2 = subprocess.run(["bash", "-eu", "-c", pre_reset_script], cwd=tmp_path, capture_output=True, text=True)
    assert res2.returncode == 0, res2.stderr
    c_dst = sqlite3.connect(str(tmp_path / "data" / "sentinelarc.db"))
    assert c_dst.execute("SELECT x FROM t").fetchone()[0] == "live_data"
    c_dst.close()
    assert list((tmp_path / "backups").glob("sentinelarc_*.db"))
