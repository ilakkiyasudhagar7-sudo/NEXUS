# NEXUS Stage 1 Specification: Foundation, Topology, and Schemas

## 1. Environment & Runtime Strategy

Measured host constraints:
- **Host OS:** Windows 11 Home (11.76 GiB total physical RAM, 8 logical CPUs)
- **WSL2 Ubuntu:** Kernel `6.18.58.1-microsoft-standard-WSL2` (`systemd=true`, ~5.7 GiB RAM + 2 GiB Swap)
- **Kernel Support Verified (`/proc/config.gz`):** `CONFIG_NET_SCH_NETEM=m`, `CONFIG_NET_SCH_TBF=m`, `CONFIG_BRIDGE=m`, `CONFIG_VETH=y`, `CONFIG_NF_TABLES=y`, `CONFIG_IP_NF_IPTABLES=m`, `CONFIG_CGROUPS=y`.

**Runtime Decision:**
1. **Native Docker Engine inside WSL2 Ubuntu** (not Docker Desktop for Windows) to save ~1.5–2.5 GiB RAM and gain direct Linux network-namespace / `tc netem` control. Docker auto-start is disabled (`systemctl disable docker.service docker.socket`) and `ilakk` is kept out of the `docker` group; `docker` and `fault_injector --execute` are invoked explicitly via `sudo`.
2. **Python 3.11** pinned inside Docker service images (`python:3.11-slim`) and in `/home/ilakk/.venvs/nexus` (via `uv`) to avoid wheel incompatibility on host Python 3.14.
3. **Runtime DBs in WSL2 native storage (`/var/lib/nexus/` or Docker volumes)** rather than `/mnt/c` (9P) to preserve POSIX permissions and SQLite/DuckDB write performance.

---

## 2. Finalized Four-Service Topology

We avoid a flat linear chain (`A -> B -> C -> D`) because linear chains cannot separate downstream node failures from link failures or support traffic branching.

```text
[loadgen] ──(nexus_edge: 172.28.1.0/24)──► [gateway]
                                               │ (nexus_core: 172.28.2.0/24)
                                      ┌────────┴────────┐
                                      ▼                 ▼
                                   [auth]           [compute]
                                                        │
                                                        ▼
                                                    [storage]
```

### Service Roles & Failure Semantics
1. **`gateway`** (`nexus-gateway`): Entry HTTP API (`POST /work`, `GET /read`, `GET /health`). Enforces downstream timeouts and bounded connection pools. Calls `auth` (`POST /verify`) then `compute` (`POST /process`).
2. **`auth`** (`nexus-auth`): Deterministic token verification (bounded CPU work + in-memory cache). Failures here cause immediate `401`/`503` spikes at `gateway` and **traffic starvation** at `compute`/`storage`.
3. **`compute`** (`nexus-compute`): Stateful-pool worker with configurable concurrency limit and retry budget. Calls `storage` (`POST /commit` or `GET /fetch`). Saturates when `storage` or `compute->storage` degrades.
4. **`storage`** (`nexus-storage`): SQLite-backed / in-memory KV store with optional lock-contention and simulated I/O latency hooks.

### Why Two Docker Networks?
- `nexus_edge` isolates the traffic generator from internal services (`auth`, `compute`, `storage`), forcing all external load through `gateway`.
- `nexus_core` isolates inter-service RPCs so `tc netem` / `iptables` faults injected on a specific container's `nexus_core` veth interface do not corrupt `loadgen -> gateway` measurement probes unless explicitly targeted.

---

## 3. Data Schemas & Ground-Truth Isolation

### Isolation Mechanism
1. The **Fault Injector** and **Experiment Runner** run under a privileged host context and write exclusively to `/var/lib/nexus/ground_truth/ledger.db` (owned by `root:root`, mode `0600`).
2. The **Telemetry Aggregator** and **Control Plane** (`control_plane/`) run as an unprivileged user/container with **zero filesystem mounts** to `/var/lib/nexus/ground_truth/` and **no access** to `tc`/`iptables`/Docker fault-injection commands during Stage 1.
3. Only the **Offline Evaluator** (`eval/`), invoked *after* an experiment terminates, reads both `ledger.db` and `control_plane_audit.db` to score performance.

### Core Schema Contracts (Stage 1)
1. **`ExperimentConfig`** (input YAML):
   - `experiment_id: str`, `seed: int`, `duration_sec: int`, `warmup_sec: int`
   - `workload`: `{profile: "steady" | "ramp" | "benign_spike", base_rps: float, peak_rps: float}`
   - `faults`: list of `{fault_class, target_type: "link" | "service", target: str, start_sec: int, duration_sec: int, params: dict}`
2. **`GroundTruthEvent`** *(isolated)*:
   - `event_id: str`, `experiment_id: str`, `fault_class: str`, `target_type: str`, `target_id: str`, `params_json: str`, `t_inject_ns: int`, `t_clear_ns: int`
3. **`SpanRecord`** *(telemetry)*:
   - `trace_id: str`, `span_id: str`, `parent_span_id: str | None`, `service: str`, `peer_service: str | None`, `endpoint: str`, `status_code: int`, `start_ns: int`, `duration_ms: float`, `retry_attempt: int`
   - *Implementation note:* Stage 1 services emit structured JSON server spans directly to container stdout with route-normalized `endpoint` (e.g. `GET /read/{key}`); `peer_service` is inferred during M1.3 aggregation by joining `parent_span_id -> parent.service`.
4. **`MetricTick`** *(1-second window, per entity)*:
   - `ts_sec: int`, `entity_id: str`, `entity_type: "service" | "link"`, `rps: float`, `error_rate: float`, `p50_ms: float`, `p95_ms: float`, `p99_ms: float`, `inflight: int`, `cpu_pct: float`, `mem_mb: float`, `rtt_ms: float | None`, `packet_drop_pct: float | None`
5. **`AnomalyAlert`** *(Stage 1 detector output)*:
   - `alert_id: str`, `experiment_id: str`, `ts_sec: int`, `entity_id: str`, `signal: str`, `score: float`, `threshold: float`, `is_anomalous: bool`

---

## 4. Stage 1 Milestones & Acceptance Criteria

### Milestones
- **M1.0 (Current):** Environment verification, Docker Engine setup in WSL2, repository foundation.
- **M1.1:** Four-service Docker Compose testbed (`gateway`, `auth`, `compute`, `storage`) + deterministic health/load test.
- **M1.2:** Seeded traffic generator (steady + benign flash-crowd spike) + `tc netem` / `iptables` / `docker update` fault injector + isolated `ledger.db`.
- **M1.3:** Multi-layer telemetry pipeline (OTel spans + 1s container/link metrics into Parquet/DuckDB).
- **M1.4:** Baseline anomaly detector (Rolling Median/MAD + EWMA + SLO burn) + offline evaluator (`eval/`).

### Stage 1 Exit Gate (All Must Pass Before Stage 2)
1. **Reproducibility:** 6 fault classes × 3 seeds produce consistent SLO impact (±10% p99/error-rate variance).
2. **Telemetry Integrity:** ≥99% trace completeness and 1s metric continuity during fault injection.
3. **Detector Quality:** Recall ≥ 0.90 on injected faults, False Alarm Rate ≤ 0.02/min during 30-min fault-free benign-spike runs, median detection delay ≤ 5s from SLO breach.
