# NEXUS Engineering Progress Log

## Completed
- **[M1.0] Environment Inspection, Setup & Verification:**
  - Audited Windows 11 host (11.76 GiB RAM, 8 vCPU) and WSL2 Ubuntu (`26.04.1 LTS resolute`, kernel `6.18.58.1-microsoft-standard-WSL2`, `systemd=true`, 5.7 GiB RAM).
  - Installed native `docker.io` (`29.1.3`), `docker-compose-v2` (`2.40.3+ds1-0ubuntu1`), `iptables` (`1.8.11`), loaded `sch_netem` / `sch_tbf`, disabled Docker boot auto-start, kept `ilakk` out of `docker` group, and created `/var/lib/nexus/ground_truth` (`0700`, `root:root`).
  - Verified Docker bridge + host-`veth` `tc netem` (+100 ms RTT) and cleanup (`logs/m1_verify.log`).
- **[M1.1] Four-Service Docker Compose Testbed:**
  - Implemented `services/common/runtime.py`, `services/{gateway,auth,compute,storage}/app.py`, `services/Dockerfile`, and `docker-compose.yml` (`nexus_edge` + `nexus_core`).
- **[M1.2 + Part A/B/C Audit] Schemas, Loadgen, Hardened Fault Injector & DX CLI:**
  - Provisioned user-space `uv 0.13.13`, Python `3.11.18`, and `/home/ilakk/.venvs/nexus`.
  - Implemented `schemas/` (`models.py`, `ledger.py`), `loadgen/` (`profiles.py`, `runner.py`, `cli.py`), `fault_injector/` (`commands.py`, `injector.py`, `cli.py`), `scripts/nexus.sh`, and `configs/baseline_*.yaml`.
  - **Live Part A Audit (`logs/m1_2_nofault_integration.log`, exit code `0`):**
    - Verified dual-bridge network isolation (`gateway` on `edge`+`core`; `auth`/`compute`/`storage` on `core` only, 0 host ports) and combined RSS ~201.5 MiB.
    - Verified live `FaultInjector` PID/`nexus_core` IP/`egress_iface` resolution (read-only).
    - Verified 4-hop `trace_id` propagation and `parent_span_id` linkage (`gateway` → `auth` & `compute` → `storage`).
    - Verified zero-error traffic across all 3 profiles (`steady`: 157/157 HTTP 200, `p50=27.57ms`, `p95=46.11ms`; `ramp`: 207/207 HTTP 200, `p50=27.66ms`, `p95=44.23ms`; `benign_spike`: 232/232 HTTP 200, `p50=28.52ms`, `p95=68.33ms`) and complete teardown.
- **[M1.3–M1.4] Telemetry Pipeline, Baseline Detector & Stage 1 Benchmark Exit Gate:**
  - Implemented `telemetry/` (`aggregator.py`, `store.py` DuckDB+Parquet, `collector.py`), `control_plane/detector.py` (poisoning-resistant Rolling Median/MAD + EWMA), `eval/scorer.py`, and `eval/run_stage1.py`.
  - Diagnosed and fixed 3 live-run bugs: `LINK_PROBE_SCRIPT` `SyntaxError`, `asyncio` event-loop CPU blocking (offloaded via `asyncio.to_thread`), `poll_loop` wall-clock timestamp drift, EWMA ghost-tail alerts, and stale `ledger.db` event overwrite.
  - **Verified Unit/Safety Suite (`task-547`, exit code `0`):** `ruff check .` passed (0 errors), `pytest -v tests/` passed **27/27** in `11.98s`.
  - **Verified Stage 1 Live Fault Suite (`data/stage1_runs/stage1_summary.json`, `task-554`, exit code `0`):**
    - `total_runs=7` (`benign_spike` + `net_delay`, `net_loss`, `net_bw_cap`, `net_partition`, `cpu_throttle`, `service_pause`).
    - **`min_telemetry_completeness`: `1.000`** across all 7 runs.
    - **`overall_recall`: `1.00`** (`6/6` fault classes detected), **`median_detection_delay_sec`: `0.0s`**.
    - **`benign_spike`:** `p95=76.23ms`, `5xx=0`, **`far_per_min=0.0`** (0 false alarms under 45 RPS spike).
    - `net_delay`, `net_loss`, `net_bw_cap`, `service_pause`: `far_per_min=0.0`.
    - *Known Stage 1 limitation recorded:* `net_partition` and `cpu_throttle` showed 1 residual alert tick at `ts_sec=25` (`far_per_min=15.0` due to short 4s post-grace denominator) from EWMA heat lingering after `2000ms` timeout recovery; Stage 2's verifier must evaluate recovery on raw post-settle windows rather than hot EWMA state.

## In Progress (Stage 2: Automated Remediation, Verification & Rollback)
- [ ] Add safe runtime policy knobs (`/_policy`) to `gateway` and `compute` (rate limit, circuit breaker, timeout/retry tuning, read-cache fallback) without touching fault-injector state.
- [ ] Implement `control_plane/actuator.py` (reversible actions + rollback snapshots + cooldown lock), `control_plane/verifier.py` (independent raw-window recovery & collateral-damage verifier), and `control_plane/remediation_loop.py`.
- [ ] Add comprehensive Stage 2 unit & adversarial tests (wrong-action rollback, zero oscillation, cooldown enforcement).

## Pending (Stages 3–6)
- [ ] Stage 3: Dynamic dependency discovery, causal RCA ranking, and uncertainty-calibrated abstention.
- [ ] Stage 4: Hybrid counterfactual digital twin & risk-aware intervention gating.
- [ ] Stage 5: Lineage/Bayesian Red-Team fault search vs Blue-Team hardening & held-out evaluation.
- [ ] Stage 6: Scale-up (20–50 services), B0–B3 baselines, ablations, and final research report.
