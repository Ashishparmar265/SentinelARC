"""Tests for S2: internal ports closed and Prometheus admin API removed."""

from pathlib import Path

import yaml


def test_compose_optimized_only_caddy_exposes_public_ports():
    compose_path = Path(__file__).resolve().parent.parent / "docker-compose.optimized.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data["services"]

    for name, svc in services.items():
        if name == "caddy":
            ports = svc.get("ports", [])
            assert any("80:80" in str(p) for p in ports)
            assert any("443:443" in str(p) for p in ports)
        else:
            for port_entry in svc.get("ports", []):
                assert str(port_entry).startswith("127.0.0.1:"), (
                    f"Service {name} exposes non-loopback port {port_entry}"
                )


def test_prometheus_admin_api_disabled():
    compose_path = Path(__file__).resolve().parent.parent / "docker-compose.optimized.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    prom_cmd = data["services"]["prometheus"].get("command", [])
    assert not any("--web.enable-admin-api" in str(arg) for arg in prom_cmd)


def test_no_privileged_or_phantom_supervisor_in_production_compose_or_dockerfile():
    root = Path(__file__).resolve().parent.parent
    compose_text = (root / "docker-compose.optimized.yml").read_text(encoding="utf-8")
    data = yaml.safe_load(compose_text)
    for name, svc in data["services"].items():
        assert svc.get("privileged") is not True, f"Service {name} must not run privileged"
    assert "5673" not in compose_text
    assert "experimental_snapshots" not in compose_text

    dockerfile_text = (root / "docker" / "agents.Dockerfile").read_text(encoding="utf-8")
    for forbidden in ("criu", "zstd", "/app/interceptor", "lifecycle_manager.sh"):
        assert forbidden not in dockerfile_text
