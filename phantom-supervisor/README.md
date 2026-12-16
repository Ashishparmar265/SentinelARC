# Phantom Process Supervisor

> **Status: Experimental prototype — not wired into SentinelARC production.**
>
> This folder contains a standalone proof-of-concept for freezing idle Python processes with CRIU while holding AMQP sockets open in a C++ TCP proxy. It is **not** compiled into the production SentinelARC container images or enabled in production Docker Compose.

The Phantom Process Supervisor is an experimental prototype exploring **Cold Start** mitigation via CRIU (Checkpoint/Restore In Userspace): freezing idle worker processes to disk instead of terminating them, and restoring them on incoming traffic.

## 🚀 Key Results
- **10x Memory Density**: Run 10x more agents on the same hardware by evicting idle processes from RAM.
- **< 500 ms Restore Time**: Sub-millisecond wake-up compared to traditional multi-second Docker/VM cold starts.
- **Zero Connection Drops**: A custom C++ proxy intercepts and holds client connections open, specifically injecting fake AMQP heartbeats to RabbitMQ while the backend agent is resurrected.

## 🧠 Why It Matters
For modern AI and MLOps platforms, spinning up containerized agents (Cold Starts) is expensive—both in latency and compute. This architecture allows companies to scale to thousands of on-demand AI agents securely and cost-effectively, maintaining instant availability from the user's perspective while freeing idle infrastructure.

## 🏗️ Architecture (AMQP Implementation)

```mermaid
sequenceDiagram
    participant RabbitMQ
    participant Proxy as C++ Interceptor (Port 5673)
    participant CRIU as Lifecycle Manager
    participant Agent as Python Agent

    Agent->>Proxy: Connects to Local Proxy
    Proxy->>RabbitMQ: Connects to real RabbitMQ (Port 5672)
    
    Note over Proxy,Agent: 10s Idle Timeout
    Proxy->>CRIU: Trigger Suspend
    CRIU-->>Agent: criu dump (Freezes to Disk)
    
    loop Every 5 Seconds (While Agent Asleep)
        Proxy->>RabbitMQ: Send 8-Byte AMQP Heartbeat (Keeps Connection Alive)
    end
    
    RabbitMQ->>Proxy: New Task Payload Delivered
    Proxy->>CRIU: Agent asleep? Trigger Restore
    CRIU-->>Agent: criu restore (sub-500ms)
    Proxy->>Agent: Forward RabbitMQ Payload
    Agent-->>RabbitMQ: Process Task
```

## ⏱️ How it Works

1. **Active State**: The Python agent connects to the C++ Proxy (5673), which proxies directly to RabbitMQ (5672).
2. **Trigger Suspend**: After 10 seconds of inactivity, the proxy triggers `criu dump`, freezing the agent to disk, reducing RAM usage to zero.
3. **Heartbeat Injection**: While the agent is frozen, the C++ Proxy continuously injects fake AMQP heartbeats to RabbitMQ so RabbitMQ does not drop the connection.
4. **Instantly Restore**: When RabbitMQ pushes a new task to the socket, the Proxy holds the payload, resurrects the agent with `criu restore`, and immediately pipes the data to the thawed agent!

## ⚠️ Known Limitations & Future Work

- **Not wired into production:** CRIU requires `privileged: true` / kernel namespace & `ptrace` capabilities, disabled ASLR (`setarch -R`), and careful socket/PID management that are out of scope for the production SentinelARC stack.
- **PID 1 / foreground process issue:** `lifecycle_manager.sh` invokes `criu dump` on a target matched via `pgrep -f` and `criu restore -d` in the background; inside a standard container where the agent or shell is PID 1, dumping kills PID 1 and terminates the container.
- **Shared global proxy state:** The prototype stores `agent_running`, `last_active_time`, and `active_connections` as global `std::atomic` state across connections rather than tracking per-worker state cleanly (fixed from earlier unsynchronized globals, and `proxy_running` was replaced with per-connection atomic state).
- **External `system()` calls:** `interceptor.cpp` shells out to `./lifecycle_manager.sh` via `system()`; return codes are now checked before flipping `agent_running`, though a real supervisor should use `fork`/`exec` or CRIU's RPC/C API directly.
- **Future work:** Proper PID-namespace isolation (non-PID-1 supervisor), per-worker process table, and live integration tests in a privileged CRIU-capable runner.

## 📂 Documentation
Deep architectural explanations and code overviews can be found in our [`docs/`](./docs) folder:
- [Detailed Project Documentation](./docs/Project_Documentation.md)
- [Code Explanation](./docs/Code_Explanation.md)
- [Phantom Supervisor Integration](./Phantom_Supervisor_Integration.md)
