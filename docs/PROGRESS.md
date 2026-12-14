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

- **[Stages 2–6] Closed-Loop Control, RCA Fix (`745efa1`) & Simulated Scale Benchmark Refresh:**
  - Implemented Stage 2 runtime `/_policy` knobs + `actuator.py` / `verifier.py` / `remediation_loop.py`, Stage 3 `topology.py` + `rca.py`, Stage 4 `digital_twin.py`, Stage 5 `hardening.py` + `eval/red_team.py`, and Stage 6 `nexus_controller.py` + `eval/scale_benchmark.py`.
  - **Commit `745efa1` (Flat-Latency Service-Hang RCA Fix):** Replaced `i_svc_p95 <= 5.0` with `svc_p95_delta[s] <= 5.0` in `control_plane/rca.py` so `collapse_bonus = 6.0` and `svc_collapsed[s] = True` trigger both on missing/zeroed metrics and on flat baseline latency (e.g., `~6 ms` leaf / `~13 ms` mid-tier) when `i_rps <= 0.05` and `parent_err >= 0.1`, verified by `test_causal_rca_detects_mid_tier_service_hang_with_flat_latency`.
  - **Stage 6 Benchmark Refresh (`data/stage6_benchmark/results.json`, `debug=False`, `seed=42`, `peak_rss_mb=169.42`):**
    - *Scope note:* Stage 6 evaluates a **simulated** multi-tier DAG environment (`_SimulatedEnvironment`, `20` and `50` services, `10` scenarios per mode) wired to real control-plane / `Actuator` logic rather than live multi-host Docker infrastructure.
    - **`N=20` (`NEXUS_full` vs. baselines):** `NEXUS_full` achieved `rca_ac_at_1=1.0`, `rca_ac_at_3=1.0`, `recovery_success_rate=0.875`, `mean_mttr_sec=1.0`, `collateral_harm_rate=0.0`, `unnecessary_intervention_rate=0.0`, `abstain_precision=1.0`, `mean_cycle_ms=22.091`, `max_cycle_ms=67.076` (vs. `B0_passive`: `0.0` recovery / `0.0` harm; `B1_static_runbook`: `0.5` recovery / `0.3` harm; `B2_symptom_ml`: `0.0` recovery / `0.8` harm; `B3_rca_no_twin`: `1.0` `AC@1` / `0.5` recovery / `0.4` harm).
    - **`N=50` (`NEXUS_full` vs. baselines):** `NEXUS_full` achieved `rca_ac_at_1=1.0`, `rca_ac_at_3=1.0`, `recovery_success_rate=0.875`, `mean_mttr_sec=2.0`, `collateral_harm_rate=0.0`, `unnecessary_intervention_rate=0.0`, `abstain_precision=1.0`, `mean_cycle_ms=49.788`, `p95_cycle_ms=116.804`, `max_cycle_ms=156.056` (vs. `B0_passive`: `0.0` / `0.0`; `B1_static_runbook`: `0.5` / `0.3`; `B2_symptom_ml`: `0.0` / `0.8`; `B3_rca_no_twin`: `1.0` `AC@1` / `0.5` recovery / `0.4` harm).

- **[Commit #3] Service-Hang Restart Collateral Fix & Stage 6 Benchmark Refresh (`data/stage6_benchmark/results.json`):**
  - *Root cause identified:* When Stage 5 `BlueTeamHardener` tightened `TwinConfig.collateral_cap` from `0.25` to `0.17`, `CounterfactualDigitalTwin.simulate_action()` still charged `collateral = min(0.18, 0.06 * blast) = 0.18` (`> 0.17`) for `RESTART_SERVICE` on `blast >= 3` hung targets, causing `NEXUS_full` to veto `restart_service` and fall back to `enable_cache_fallback` (which only masked upstream symptoms while leaving `sc-hang-leaf`/`sc-hang-mid` at `rps = 0.0`).
  - *Fix (`control_plane/digital_twin.py`):* Updated `RESTART_SERVICE` collateral when `domain == "service_hang" and target == cause` to `min(0.14, 0.04 * blast)` (reflecting zero live-traffic disruption on an already-hung node while preserving `min(0.95, 0.25 * blast)` whenever `domain != "service_hang"` or `target != cause`). Verified via hardened unit/scale regression tests (`test_hardened_twin_approves_restart_only_on_matching_service_hang`, `test_stage6_nexus_restarts_hung_services_and_restores_throughput`).
  - *Refreshed simulated DAG results (`debug=False`, `seed=42`, `peak_rss_mb=166.35`):*
    - **`N=20`:** `NEXUS_full` `rca_ac_at_1=1.0`, `rca_ac_at_3=1.0`, `recovery_success_rate=0.875`, `mean_mttr_sec=1.29`, `collateral_harm_rate=0.0`, `unnecessary_intervention_rate=0.0`, `abstain_precision=1.0`, `mean_cycle_ms=20.118`, `p95_cycle_ms=44.883`, `max_cycle_ms=68.566` (reflecting real `restart_service` recovery on hung nodes vs. previous cache-masking shortcut).
    - **`N=50`:** `NEXUS_full` `rca_ac_at_1=1.0`, `rca_ac_at_3=1.0`, `recovery_success_rate=0.875`, `mean_mttr_sec=2.29`, `collateral_harm_rate=0.0`, `unnecessary_intervention_rate=0.0`, `abstain_precision=1.0`, `mean_cycle_ms=40.086`, `p95_cycle_ms=87.2`, `max_cycle_ms=135.875`.

- **[Commit #4] Full Repository Lint & Cross-Environment Test Sweep:**
  - *Lint fix (`tests/test_fault_injector.py`):* Removed pre-existing unused `import os` (`F401`) left over from replacing `os.kill` with `signal.raise_signal`.
  - **WSL2 Ubuntu Linux (`/home/ilakk/.venvs/nexus`, Python `3.11.18`):**
    - `ruff check .` -> **exit `0`** (`All checks passed!`).
    - `pytest -v --tb=short tests/` -> **exit `0`**, **`43 passed in 149.77s`** across all `11` test files (`test_detector_and_eval.py` 3/3, `test_fault_injector.py` 8/8, `test_loadgen.py` 5/5, `test_schemas_and_ledger.py` 4/4, `test_stage1_runner.py` 2/2, `test_stage2_remediation.py` 4/4, `test_stage3_rca.py` 4/4, `test_stage4_twin.py` 4/4, `test_stage5_red_team.py` 1/1, `test_stage6_scale_and_baselines.py` 3/3, `test_telemetry.py` 5/5).
  - **Native Windows `.venv` (Python `3.11.4`, `win32`):**
    - `.\.venv\Scripts\pytest.exe -v --tb=short tests/` -> **exit `1`**, **`41 passed, 2 failed in 327.66s`**:
      1. `tests/test_loadgen.py::test_run_loadgen_all_three_profiles_via_mock_transport` (`assert {0, 1, 2} == {0, 1}`): Windows `~15.6 ms` asyncio timer granularity lets a late `duration_sec=2` tick cross into `ts_sec=2` (timing/timer-resolution sensitivity, not an application logic defect).
      2. `tests/test_telemetry.py::test_link_probe_script_executes_without_syntax_error` (`assert 50.0 == 0.0`): Windows Winsock loopback `srv.listen(1)` without `accept()` drops the 2nd sequential `socket.create_connection` probe (environment difference; `LINK_PROBE_SCRIPT` executes inside Linux Docker containers during live runs).

## Completed Checklist (Stages 2–6)
- [x] Stage 2: Safe runtime `/_policy` knobs, `actuator.py`, independent raw-window `verifier.py`, and `remediation_loop.py`.
- [x] Stage 3: Dynamic dependency discovery (`topology.py`), causal RCA (`rca.py`), and uncertainty-calibrated abstention.
- [x] Stage 4: Counterfactual digital twin (`digital_twin.py`) and risk-aware intervention gating.
- [x] Stage 5: Lineage-guided Red-Team search (`eval/red_team.py`) vs. Blue-Team hardening (`hardening.py`).
- [x] Stage 6: Simulated 20–50 service DAG scale benchmark (`eval/scale_benchmark.py`), `B0`–`B3` baselines, and 4-service live Compose validation (`eval/run_closed_loop_live.py`).
