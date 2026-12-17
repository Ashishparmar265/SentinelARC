"""Review fixes: no retired Groq model IDs in defaults, and every worker exposes metrics Prometheus scrapes."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
RETIRED_MODELS = ("llama-3.1-8b-instant",)
DEFAULT_MODEL_FILES = (
    "async_main.py",
    "streamlit_app.py",
    ".env.example",
    "docker-compose.yml",
    "docker-compose.optimized.yml",
    "docs/ENVIRONMENT_VARIABLES.md",
)


def test_default_chat_models_do_not_include_retired_groq_models():
    for rel in DEFAULT_MODEL_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for model in RETIRED_MODELS:
            assert model not in text, f"Retired Groq model {model!r} still referenced in {rel}"


def _env_dict(service: dict) -> dict[str, str]:
    env = service.get("environment", {})
    if isinstance(env, dict):
        return {k: str(v) for k, v in env.items()}
    return dict(item.split("=", 1) for item in env)


def test_every_worker_serves_metrics_and_is_scraped():
    compose = yaml.safe_load((ROOT / "docker-compose.optimized.yml").read_text(encoding="utf-8"))
    workers = {name: svc for name, svc in compose["services"].items() if name.startswith("worker-")}
    assert len(workers) == 7

    prom = yaml.safe_load((ROOT / "monitoring/prometheus.yml").read_text(encoding="utf-8"))
    targets = {
        target
        for job in prom["scrape_configs"]
        for cfg in job.get("static_configs", [])
        for target in cfg.get("targets", [])
    }

    for name, svc in workers.items():
        env = _env_dict(svc)
        assert env.get("METRICS_ENABLED") == "true", f"{name} has metrics disabled"
        assert env.get("METRICS_HOST") == "0.0.0.0", f"{name} metrics bound to loopback, unscrapable"
        assert f"{name}:9090" in targets, f"Prometheus does not scrape {name}"
        assert "ports" not in svc, f"{name} must not publish ports to the host"
