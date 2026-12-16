# Unmaintained Experimental Kubernetes Manifests

> **Status: Experimental & Unmaintained.** Do NOT deploy these manifests as-is to production.

This directory contains archived draft Kubernetes YAML manifests moved out of `k8s/` during the SentinelARC credibility & hygiene cleanup (`A5`). The production deployment uses Docker Compose (`docker-compose.optimized.yml`).

## Known Gaps (Why These Manifests Are Not Production-Ready)

- References legacy container image names (`agents:latest`) that are not built or pushed by CI.
- Missing Namespace manifest, ConfigMap/Secret creation from `.env`, and a PersistentVolumeClaim (PVC) for SQLite/report storage.
- Missing Streamlit frontend Deployment and Service, and missing per-agent worker Deployments (`python -m src.worker --agent <name>`).
- `deploy.sh` still assumes legacy paths and old resource names.
- Readiness/liveness probes, resource limits, and TLS ingress have not been validated against a live cluster.
