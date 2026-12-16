"""Tests for P2: production containers copy source code and omit source bind mounts."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_streamlit_dockerfile_copies_src():
    text = (REPO_ROOT / "docker" / "streamlit.Dockerfile").read_text(encoding="utf-8")
    assert "COPY src/" in text
    assert "COPY streamlit_app.py" in text


def test_production_compose_has_no_source_bind_mounts():
    forbidden = ("./src", "./async_main.py", "./streamlit_app.py")
    for fname in ("docker-compose.optimized.yml", "docker-compose.yml"):
        data = yaml.safe_load((REPO_ROOT / fname).read_text(encoding="utf-8"))
        for svc_name, svc in data["services"].items():
            for vol in svc.get("volumes", []):
                vol_str = str(vol)
                for bad in forbidden:
                    assert bad not in vol_str, f"{fname} service {svc_name} bind-mounts source {vol_str}"


def test_dev_compose_provides_source_bind_mounts():
    dev_path = REPO_ROOT / "docker-compose.dev.yml"
    assert dev_path.exists()
    data = yaml.safe_load(dev_path.read_text(encoding="utf-8"))
    agent_vols = [str(v) for v in data["services"]["synapse-agents"]["volumes"]]
    ui_vols = [str(v) for v in data["services"]["synapse-streamlit"]["volumes"]]
    assert any("./src:/app/src" in v for v in agent_vols)
    assert any("./async_main.py:/app/async_main.py" in v for v in agent_vols)
    assert any("./src:/app/src" in v for v in ui_vols)
    assert any("./streamlit_app.py:/app/streamlit_app.py" in v for v in ui_vols)
