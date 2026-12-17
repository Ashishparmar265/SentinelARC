#!/usr/bin/env python3
"""
System Health Check Script

Validates that all SentinelARC services are running and healthy
before executing end-to-end tests.
"""

import asyncio
import subprocess
import sys
import time
from pathlib import Path


class SystemHealthChecker:
    """
    Comprehensive health check for SentinelARC deployment.

    Validates:
    - Docker containers are running
    - Services respond to health checks
    - RabbitMQ is accessible
    - MCP servers are responding
    """

    def __init__(self):
        self.worker_agents = [
            "orchestrator",
            "search_agent",
            "extraction_agent",
            "fact_checker_agent",
            "synthesis_agent",
            "file_save_agent",
            "logger_agent",
        ]
        self.docker_services = [
            "synapse-rabbitmq",
            "synapse-agents",
            "synapse-streamlit",
            "sentinelarc-worker-orchestrator",
            "sentinelarc-worker-search",
            "sentinelarc-worker-extraction",
            "sentinelarc-worker-grounding",
            "sentinelarc-worker-synthesis",
            "sentinelarc-worker-file-save",
            "sentinelarc-worker-logger",
        ]

        # Only Caddy publishes ports, so in-network endpoints are probed from inside the API container.
        self.http_endpoints = {
            "Agents API": "http://127.0.0.1:8000/health",
        }

    def check_docker_containers(self) -> dict[str, bool]:
        """Check if all required Docker containers are running."""
        print("🐳 Checking Docker containers...")

        container_status = {}

        try:
            # Get running containers
            result = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}}:{{.Status}}"],
                capture_output=True,
                text=True,
                check=True
            )

            running_containers = {}
            for line in result.stdout.strip().split('\n'):
                if ':' in line:
                    name, status = line.split(':', 1)
                    running_containers[name] = 'Up' in status

            # Check each required service
            for service in self.docker_services:
                is_running = running_containers.get(service, False)
                container_status[service] = is_running

                status_icon = "✅" if is_running else "❌"
                print(f"  {status_icon} {service}: {'Running' if is_running else 'Not Running'}")

        except subprocess.CalledProcessError as e:
            print(f"❌ Error checking Docker containers: {e}")
            for service in self.docker_services:
                container_status[service] = False

        return container_status

    async def check_http_endpoints(self) -> dict[str, dict]:
        """Check HTTP endpoint health."""
        print("🌐 Checking HTTP endpoints...")

        endpoint_status = {}

        probe = (
            "import sys,time,urllib.request,urllib.error\n"
            "t=time.time()\n"
            "try:\n"
            "    code=urllib.request.urlopen(sys.argv[1], timeout=10).status\n"
            "except urllib.error.HTTPError as e:\n"
            "    code=e.code\n"
            "print(code, round((time.time()-t)*1000,1))\n"
        )
        for name, url in self.http_endpoints.items():
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["docker", "exec", "synapse-agents", "python", "-c", probe, url],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=True,
                )
                code_str, ms_str = result.stdout.split()
                status = int(code_str)
                endpoint_status[name] = {
                    "healthy": status == 200,
                    "status_code": status,
                    "response_time_ms": float(ms_str),
                }
                status_icon = "✅" if status == 200 else "❌"
                print(f"  {status_icon} {name}: {status} ({ms_str}ms)")

            except Exception as e:
                endpoint_status[name] = {
                    "healthy": False,
                    "status_code": None,
                    "error": str(e)
                }
                print(f"  ❌ {name}: {e}")

        return endpoint_status

    def check_rabbitmq_connection(self) -> dict[str, any]:
        """Check the broker and per-agent queues with rabbitmqctl inside the container (no credentials needed)."""
        print("🐰 Checking RabbitMQ connection...")

        rabbitmq_status = {
            "accessible": False,
            "queues_exist": False,
            "missing_queues": [],
            "error": None
        }

        try:
            subprocess.run(
                ["docker", "exec", "synapse-rabbitmq", "rabbitmq-diagnostics", "-q", "ping"],
                capture_output=True, text=True, timeout=15, check=True,
            )
            rabbitmq_status["accessible"] = True
            print("  ✅ RabbitMQ broker responding")

            result = subprocess.run(
                [
                    "docker", "exec", "synapse-rabbitmq",
                    "rabbitmqctl", "-q", "list_queues", "name", "messages", "consumers",
                ],
                capture_output=True, text=True, timeout=15, check=True,
            )
            queues = {}
            for line in result.stdout.strip().splitlines():
                parts = line.split()
                if len(parts) == 3 and parts[1].isdigit():
                    queues[parts[0]] = {"messages": int(parts[1]), "consumers": int(parts[2])}

            missing = [a for a in self.worker_agents if queues.get(f"agent.{a}", {}).get("consumers", 0) < 1]
            rabbitmq_status["missing_queues"] = missing
            rabbitmq_status["queues_exist"] = not missing
            for agent in self.worker_agents:
                q = queues.get(f"agent.{agent}")
                ok = bool(q and q["consumers"] >= 1)
                detail = f"{q['consumers']} consumer(s), {q['messages']} queued" if q else "queue missing"
                print(f"  {'✅' if ok else '❌'} agent.{agent}: {detail}")

        except subprocess.TimeoutExpired:
            rabbitmq_status["error"] = "Connection timeout"
            print("  ❌ RabbitMQ check timed out")
        except subprocess.CalledProcessError as e:
            rabbitmq_status["error"] = (e.stderr or str(e)).strip()
            print(f"  ❌ RabbitMQ not reachable: {rabbitmq_status['error']}")
        except Exception as e:
            rabbitmq_status["error"] = str(e)
            print(f"  ❌ RabbitMQ check failed: {e}")

        return rabbitmq_status

    def check_project_structure(self) -> dict[str, bool]:
        """Verify project structure and key files exist."""
        print("📁 Checking project structure...")

        required_files = [
            "async_main.py",
            "docker-compose.yml",
            "requirements.txt",
            "src/agents/async_orchestrator.py",
            "src/web_fetch.py",
            "src/message_bus/rabbitmq_bus.py"
        ]

        structure_status = {}

        project_root = Path(__file__).parent.parent

        for file_path in required_files:
            full_path = project_root / file_path
            exists = full_path.exists()
            structure_status[file_path] = exists

            status_icon = "✅" if exists else "❌"
            print(f"  {status_icon} {file_path}")

        return structure_status

    async def run_comprehensive_health_check(self) -> dict[str, any]:
        """Run all health checks and return comprehensive status."""
        print("🏥 Starting SentinelARC Health Check")
        print("=" * 50)

        health_report = {
            "timestamp": time.time(),
            "overall_healthy": True,
            "checks": {}
        }

        # Check 1: Project structure
        structure_status = self.check_project_structure()
        health_report["checks"]["project_structure"] = structure_status

        if not all(structure_status.values()):
            health_report["overall_healthy"] = False
            print("\n❌ Project structure check failed!")

        print()

        # Check 2: Docker containers
        container_status = self.check_docker_containers()
        health_report["checks"]["docker_containers"] = container_status

        if not all(container_status.values()):
            health_report["overall_healthy"] = False
            print("\n❌ Some Docker containers are not running!")
            print("Run: docker-compose up -d --build")

        print()

        # Check 3: HTTP endpoints (only if containers are running)
        if any(container_status.values()):
            endpoint_status = await self.check_http_endpoints()
            health_report["checks"]["http_endpoints"] = endpoint_status

            if not all(ep["healthy"] for ep in endpoint_status.values()):
                health_report["overall_healthy"] = False
                print("\n⚠️ Some HTTP endpoints are not healthy!")
        else:
            print("⏭️ Skipping HTTP endpoint checks (containers not running)")
            health_report["checks"]["http_endpoints"] = {}

        print()

        # Check 4: RabbitMQ
        rabbitmq_status = self.check_rabbitmq_connection()
        health_report["checks"]["rabbitmq"] = rabbitmq_status

        if not rabbitmq_status["accessible"]:
            health_report["overall_healthy"] = False
            print("\n❌ RabbitMQ is not accessible!")

        # Summary
        print("\n" + "=" * 50)
        if health_report["overall_healthy"]:
            print("✅ SYSTEM HEALTHY - Ready for E2E testing!")
        else:
            print("❌ SYSTEM ISSUES DETECTED - Fix before testing")
            print("\nQuick fixes:")
            print("1. docker-compose up -d --build")
            print("2. Wait 30 seconds for services to start")
            print("3. Re-run health check")

        print("=" * 50)

        return health_report


async def main():
    """Main health check execution."""
    checker = SystemHealthChecker()
    health_report = await checker.run_comprehensive_health_check()

    # Exit with appropriate code
    exit_code = 0 if health_report["overall_healthy"] else 1
    sys.exit(exit_code)


if __name__ == "__main__":
    asyncio.run(main())
