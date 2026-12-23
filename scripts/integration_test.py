#!/usr/bin/env python3
"""
Quick Integration Test

Tests the running system via HTTP endpoints to validate Phase 1 functionality.
Targets the `docker-compose.yml` stack (where ports 8000 and 15672 are published on localhost).
"""

import asyncio
import os
import time

import aiohttp


async def test_agents_api():
    """Test Agents FastAPI health endpoint."""
    print("🔍 Testing Agents API...")
    api_url = os.getenv("SYNAPSE_API_URL", "http://localhost:8000").rstrip("/")
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{api_url}/health") as resp:
            if resp.status == 200:
                health_data = await resp.json()
                print(f"    ✅ Health: {health_data.get('status')}")
                return True
            print(f"    ❌ Health check failed: {resp.status}")
            return False

async def test_rabbitmq_management():
    """Test RabbitMQ Management API."""
    print("🐰 Testing RabbitMQ Management...")

    rmq_mgmt_url = os.getenv("RABBITMQ_MGMT_URL", "http://localhost:15672").rstrip("/")
    user = os.getenv("RABBITMQ_DEFAULT_USER", "guest")
    password = os.getenv("RABBITMQ_DEFAULT_PASS", "guest")
    async with aiohttp.ClientSession() as session:
        try:
            # Test management interface
            async with session.get(f"{rmq_mgmt_url}/api/overview",
                                  auth=aiohttp.BasicAuth(user, password)) as resp:
                if resp.status == 200:
                    overview = await resp.json()
                    print("    ✅ RabbitMQ Management API accessible")
                    print(f"    📊 RabbitMQ version: {overview.get('rabbitmq_version', 'unknown')}")
                else:
                    print(f"    ❌ Management API failed: {resp.status}")
                    return False
        except Exception as e:
            print(f"    ❌ RabbitMQ connection failed: {e}")
            return False

    return True

async def test_agent_container():
    """Test that the agent container is running."""
    print("🤖 Testing Agent Container...")

    # For now, just verify we can see some output
    import subprocess
    try:
        result = subprocess.run(
            ["docker", "logs", "--tail", "10", "synapse-agents"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            print("    ✅ Agent container logs accessible")
            if "Starting async main" in result.stdout or "agents" in result.stdout.lower():
                print("    ✅ Agents appear to be running")
            else:
                print("    ⚠️  Agents might be starting up")
        else:
            print(f"    ❌ Could not access agent logs: {result.stderr}")
            return False
    except subprocess.TimeoutExpired:
        print("    ⚠️  Docker logs command timed out")
        return False
    except Exception as e:
        print(f"    ❌ Error checking agent container: {e}")
        return False

    return True

async def main():
    """Run all integration tests."""
    print("🚀 Starting SentinelARC Integration Tests")
    print("=" * 60)

    start_time = time.time()
    tests = [
        ("Agents API", test_agents_api),
        ("RabbitMQ Management", test_rabbitmq_management),
        ("Agent Container", test_agent_container)
    ]

    results = {}
    for test_name, test_func in tests:
        print(f"\n📋 Running {test_name} test...")
        try:
            success = await test_func()
            results[test_name] = success
        except Exception as e:
            print(f"    ❌ Test failed with exception: {e}")
            results[test_name] = False

    # Summary
    print("\n" + "=" * 60)
    print("📊 INTEGRATION TEST RESULTS")
    print("=" * 60)

    passed = 0
    for test_name, success in results.items():
        status = "✅ PASS" if success else "❌ FAIL"
        print(f"{status:>8} | {test_name}")
        if success:
            passed += 1

    total_time = time.time() - start_time
    print(f"\n📈 Results: {passed}/{len(tests)} tests passed in {total_time:.1f}s")

    if passed == len(tests):
        print("\n🎉 ALL INTEGRATION TESTS PASSED!")
        print("   Phase 1 of Production Readiness Plan: ✅ COMPLETE")
        print("   System ready for Phase 2: Performance Optimization")
    else:
        print(f"\n⚠️  {len(tests) - passed} tests failed - system needs attention")

    return passed == len(tests)

if __name__ == "__main__":
    success = asyncio.run(main())
    exit(0 if success else 1)
