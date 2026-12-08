"""Stage 6 live 4-service Docker Compose closed-loop validation harness."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.actuator import Actuator, HttpPolicyTransport
from control_plane.nexus_controller import ControllerMode, NexusClosedLoopController
from control_plane.remediation_loop import LoopConfig, save_audit_jsonl
from eval.run_stage1 import _fix_owner_for_unprivileged
from fault_injector.injector import run_fault_schedule
from loadgen.runner import run_loadgen
from schemas.commands import BASELINE_SERVICE_CAPS, container_name
from schemas.ledger import DEFAULT_LEDGER_PATH, GroundTruthLedger
from schemas.models import (
    ActionType,
    ExperimentConfig,
    FaultClass,
    FaultSpec,
    MetricTick,
    TargetType,
    WorkloadConfig,
    WorkloadProfile,
)
from telemetry.aggregator import aggregate_1s_ticks
from telemetry.collector import (
    LinkProbeSample,
    ResourceSample,
    collect_compose_spans,
    poll_docker_stats_once,
    probe_core_links_once,
)
from telemetry.store import TelemetryStore


@dataclass(frozen=True)
class LiveClosedLoopResult:
    scenario_id: str
    mode: str
    fault_class: str
    loadgen_requests: int
    loadgen_5xx: int
    loadgen_p95_ms: float
    actions_executed: int
    actions_verified_ok: int
    actions_rolled_back: int
    abstained_ticks: int
    first_rca_top_cause: str | None
    pre_fault_p95_ms: float
    during_fault_p95_ms: float
    post_action_p95_ms: float
    during_fault_err: float
    post_action_err: float


def _reset_live_cluster_state(base_url: str) -> None:
    """Restore runtime policies and baseline container CPU caps between live runs."""
    transport = HttpPolicyTransport(base_url=base_url)
    transport.set_policy(
        {
            "max_rps": None,
            "auth_timeout_ms": 500.0,
            "compute_timeout_ms": 1200.0,
            "retries": 1,
            "circuit_breaker_open": False,
            "read_cache_fallback": False,
        }
    )
    transport.set_compute_policy({"storage_timeout_ms": 700.0, "retries": 1})
    for svc, caps in BASELINE_SERVICE_CAPS.items():
        subprocess.run(
            ["docker", "update", "--cpus", caps["cpus"], container_name(svc)],
            capture_output=True,
            text=True,
            check=False,
        )


def _mean_gw(ticks: list[MetricTick], start_sec: int, end_sec: int, attr: str) -> float:
    vals = [
        float(getattr(t, attr))
        for t in ticks
        if t.entity_id == "gateway" and start_sec <= t.ts_sec <= end_sec
    ]
    return round(sum(vals) / max(1, len(vals)), 3)


def run_live_closed_loop_scenario(
    cfg: ExperimentConfig,
    mode: ControllerMode,
    artifacts_root: Path,
    base_url: str = "http://127.0.0.1:8080",
    ledger_path: Path = DEFAULT_LEDGER_PATH,
) -> LiveClosedLoopResult:
    """Execute one real online closed-loop experiment against the 4-service Compose stack."""
    _reset_live_cluster_state(base_url)
    time.sleep(1.0)

    exp_dir = artifacts_root / cfg.experiment_id
    telemetry_dir = exp_dir / "telemetry"
    cp_dir = exp_dir / "control_plane"
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    cp_dir.mkdir(parents=True, exist_ok=True)

    ledger = GroundTruthLedger(ledger_path)
    since_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_origin_ns = time.time_ns()
    t0_mono = time.monotonic()
    ledger.record_experiment_start(cfg, started_ns=t_origin_ns)

    fault_thread = threading.Thread(
        target=lambda: (
            run_fault_schedule(
                experiment_id=cfg.experiment_id,
                faults=cfg.faults,
                duration_sec=cfg.duration_sec,
                ledger_path=str(ledger_path),
                dry_run=False,
            )
            if cfg.faults
            else None
        ),
        daemon=True,
    )

    loadgen_holder: dict[str, Any] = {}

    def _run_lg() -> None:
        loadgen_holder["summary"] = asyncio.run(
            run_loadgen(
                base_url=base_url,
                workload=cfg.workload,
                seed=cfg.seed,
                duration_sec=cfg.duration_sec,
                output_jsonl=exp_dir / "loadgen_outcomes.jsonl",
            )
        )

    lg_thread = threading.Thread(target=_run_lg, daemon=True)
    fault_thread.start()
    lg_thread.start()

    actuator = Actuator(policy_client=HttpPolicyTransport(base_url=base_url), dry_run=False)
    controller = NexusClosedLoopController(
        experiment_id=cfg.experiment_id,
        actuator=actuator,
        mode=mode,
        loop_cfg=LoopConfig(pre_window_sec=2, settle_sec=2, verify_window_sec=3, cooldown_sec=4),
        baseline_window_sec=cfg.warmup_sec,
    )

    all_resources: list[ResourceSample] = []
    latest_resources: dict[str, ResourceSample] = {}
    res_lock = threading.Lock()
    stop_stats = threading.Event()

    def _stats_worker() -> None:
        while not stop_stats.is_set():
            ts_est = max(0, min(cfg.duration_sec - 1, int(time.monotonic() - t0_mono)))
            samples = poll_docker_stats_once(ts_est)
            with res_lock:
                for sample in samples:
                    latest_resources[sample.service] = sample
                    all_resources.append(sample)
            stop_stats.wait(3.0)

    stats_thread = threading.Thread(target=_stats_worker, daemon=True)
    stats_thread.start()

    all_probes: list[LinkProbeSample] = []
    all_ticks: list[MetricTick] = []
    seen_spans: dict[str, Any] = {}
    first_rca_top: str | None = None

    try:
        for ts_sec in range(cfg.duration_sec):
            target_wake = t0_mono + ts_sec + 0.85
            wait = target_wake - time.monotonic()
            if wait > 0:
                time.sleep(wait)

            probes_ts = probe_core_links_once(ts_sec)
            all_probes.extend(probes_ts)
            with res_lock:
                res_ts = [
                    ResourceSample(ts_sec=ts_sec, service=s, cpu_pct=r.cpu_pct, mem_mb=r.mem_mb)
                    for s, r in latest_resources.items()
                ]

            raw_spans = collect_compose_spans(since_iso=since_iso)
            win_start_ns = t_origin_ns + ts_sec * 1_000_000_000
            win_end_ns = t_origin_ns + (ts_sec + 1) * 1_000_000_000
            spans_in_window = [s for s in raw_spans if t_origin_ns <= s.start_ns < win_end_ns]
            for s in spans_in_window:
                seen_spans[s.span_id] = s

            sec_spans = [s for s in spans_in_window if win_start_ns <= s.start_ns < win_end_ns]
            ticks_built = aggregate_1s_ticks(
                spans=sec_spans,
                resources=res_ts,
                link_probes=probes_ts,
                t_origin_ns=t_origin_ns,
                duration_sec=ts_sec + 1,
            )
            ticks_at_ts = [t for t in ticks_built if t.ts_sec == ts_sec]
            all_ticks.extend(ticks_at_ts)

            rep = controller.step(ts_sec=ts_sec, ticks_at_ts=ticks_at_ts, spans_at_ts=sec_spans)
            if first_rca_top is None and rep.diagnosis is not None and not rep.diagnosis.abstain:
                first_rca_top = rep.diagnosis.top_cause
    finally:
        stop_stats.set()
        stats_thread.join(timeout=5)

    lg_thread.join(timeout=15)
    fault_thread.join(timeout=15)
    ledger.record_experiment_end(cfg.experiment_id, ended_ns=time.time_ns())

    store = TelemetryStore(telemetry_dir)
    store.write_spans(sorted(seen_spans.values(), key=lambda s: s.start_ns))
    store.write_metrics(all_ticks)
    save_audit_jsonl(controller.loop.audit_log, cp_dir / "remediation_audit.jsonl")
    _fix_owner_for_unprivileged(exp_dir)
    _reset_live_cluster_state(base_url)

    lg = loadgen_holder["summary"]
    execs = [r for r in controller.loop.audit_log if r.state == "executed" and r.action_type != ActionType.ABSTAIN]
    ver_ok = [r for r in controller.loop.audit_log if r.state == "verified_ok"]
    rbs = [r for r in controller.loop.audit_log if r.state == "rolled_back"]
    abst = [r for r in controller.loop.audit_log if r.state == "abstained"]

    fault_start = cfg.faults[0].start_sec if cfg.faults else 12
    pre_p95 = _mean_gw(all_ticks, 2, max(2, fault_start - 1), "p95_ms")
    during_p95 = _mean_gw(all_ticks, fault_start, fault_start + 2, "p95_ms")
    post_p95 = _mean_gw(all_ticks, fault_start + 5, min(cfg.duration_sec - 2, fault_start + 10), "p95_ms")
    during_err = _mean_gw(all_ticks, fault_start, fault_start + 2, "error_rate")
    post_err = _mean_gw(all_ticks, fault_start + 5, min(cfg.duration_sec - 2, fault_start + 10), "error_rate")

    fault_label = cfg.faults[0].fault_class.value if cfg.faults else "benign_spike"
    return LiveClosedLoopResult(
        scenario_id=cfg.experiment_id,
        mode=mode.value,
        fault_class=fault_label,
        loadgen_requests=lg.total_requests,
        loadgen_5xx=lg.status_5xx,
        loadgen_p95_ms=lg.p95_ms,
        actions_executed=len(execs),
        actions_verified_ok=len(ver_ok),
        actions_rolled_back=len(rbs),
        abstained_ticks=len(abst),
        first_rca_top_cause=first_rca_top,
        pre_fault_p95_ms=pre_p95,
        during_fault_p95_ms=during_p95,
        post_action_p95_ms=post_p95,
        during_fault_err=during_err,
        post_action_err=post_err,
    )


def build_live_suite(seed: int = 42) -> list[tuple[ExperimentConfig, ControllerMode]]:
    """Build reproducible live Docker Compose suite comparing B0 passive vs NEXUS_full."""
    return [
        (
            ExperimentConfig(
                experiment_id="live-benign_spike-nexus",
                seed=seed,
                duration_sec=24,
                warmup_sec=9,
                workload=WorkloadConfig(
                    profile=WorkloadProfile.BENIGN_SPIKE,
                    base_rps=12.0,
                    peak_rps=32.0,
                    spike_start_sec=11,
                    spike_duration_sec=6,
                    read_ratio=0.3,
                ),
                faults=[],
            ),
            ControllerMode.NEXUS_FULL,
        ),
        (
            ExperimentConfig(
                experiment_id="live-net_delay-b0_passive",
                seed=seed,
                duration_sec=26,
                warmup_sec=9,
                workload=WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=15.0, read_ratio=0.3),
                faults=[
                    FaultSpec(
                        fault_class=FaultClass.NET_DELAY,
                        target_type=TargetType.LINK,
                        target="compute->storage",
                        start_sec=10,
                        duration_sec=12,
                        params={"delay_ms": 220, "jitter_ms": 15},
                    )
                ],
            ),
            ControllerMode.B0_PASSIVE,
        ),
        (
            ExperimentConfig(
                experiment_id="live-net_delay-nexus_full",
                seed=seed,
                duration_sec=26,
                warmup_sec=9,
                workload=WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=15.0, read_ratio=0.3),
                faults=[
                    FaultSpec(
                        fault_class=FaultClass.NET_DELAY,
                        target_type=TargetType.LINK,
                        target="compute->storage",
                        start_sec=10,
                        duration_sec=12,
                        params={"delay_ms": 220, "jitter_ms": 15},
                    )
                ],
            ),
            ControllerMode.NEXUS_FULL,
        ),
        (
            ExperimentConfig(
                experiment_id="live-net_loss-nexus_full",
                seed=seed,
                duration_sec=26,
                warmup_sec=9,
                workload=WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=15.0, read_ratio=0.3),
                faults=[
                    FaultSpec(
                        fault_class=FaultClass.NET_LOSS,
                        target_type=TargetType.LINK,
                        target="compute->storage",
                        start_sec=10,
                        duration_sec=12,
                        params={"loss_pct": 35.0},
                    )
                ],
            ),
            ControllerMode.NEXUS_FULL,
        ),
        (
            ExperimentConfig(
                experiment_id="live-cpu_throttle-nexus_full",
                seed=seed,
                duration_sec=26,
                warmup_sec=9,
                workload=WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=15.0, read_ratio=0.3),
                faults=[
                    FaultSpec(
                        fault_class=FaultClass.CPU_THROTTLE,
                        target_type=TargetType.SERVICE,
                        target="auth",
                        start_sec=10,
                        duration_sec=12,
                        params={"cpus": 0.02},
                    )
                ],
            ),
            ControllerMode.NEXUS_FULL,
        ),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="NEXUS live closed-loop Docker Compose validation")
    parser.add_argument("--out-dir", default="data/closed_loop_live")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    args = parser.parse_args()

    out_root = Path(args.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    suite = build_live_suite(seed=42)
    results: list[LiveClosedLoopResult] = []
    for cfg, mode in suite:
        print(f"[Live] Running {cfg.experiment_id} (mode={mode.value})...", flush=True)
        res = run_live_closed_loop_scenario(
            cfg=cfg,
            mode=mode,
            artifacts_root=out_root,
            base_url=args.base_url,
        )
        results.append(res)
        print(
            f"  rca={res.first_rca_top_cause} exec={res.actions_executed} ok={res.actions_verified_ok} "
            f"rb={res.actions_rolled_back} p95={res.during_fault_p95_ms}ms->{res.post_action_p95_ms}ms "
            f"err={res.during_fault_err:.3f}->{res.post_action_err:.3f}",
            flush=True,
        )

    summary_path = out_root / "summary.json"
    summary_path.write_text(
        json.dumps([asdict(r) for r in results], indent=2),
        encoding="utf-8",
    )
    _fix_owner_for_unprivileged(out_root)
    print(f"[Live] Saved summary to {summary_path}", flush=True)


if __name__ == "__main__":
    main()
