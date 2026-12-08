"""Stage 1 reproducible experiment runner and benchmark aggregator."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from control_plane.detector import RobustStatisticalDetector, save_alerts_jsonl
from eval.scorer import Stage1EvalReport, evaluate_experiment_dir
from fault_injector.injector import run_fault_schedule
from loadgen.runner import LoadgenSummary, run_loadgen
from schemas.ledger import DEFAULT_LEDGER_PATH, GroundTruthLedger
from schemas.models import (
    ExperimentConfig,
    FaultClass,
    FaultSpec,
    TargetType,
    WorkloadConfig,
    WorkloadProfile,
)
from telemetry.aggregator import aggregate_1s_ticks
from telemetry.collector import LinkProbeSample, ResourceSample, collect_compose_spans, poll_loop
from telemetry.store import TelemetryStore


@dataclass(frozen=True)
class ExperimentRunResult:
    config_id: str
    fault_class: str
    seed: int
    loadgen: LoadgenSummary
    eval_report: Stage1EvalReport


def build_stage1_configs(seeds: tuple[int, ...] = (42, 43, 44), duration_sec: int = 26) -> list[ExperimentConfig]:
    """Generate the Stage 1 benchmark suite: 6 fault classes x N seeds + benign_spike control."""
    warmup = 10
    fault_start = 13
    fault_dur = 8
    configs: list[ExperimentConfig] = []

    fault_templates: list[tuple[str, FaultSpec]] = [
        (
            "net_delay",
            FaultSpec(
                fault_class=FaultClass.NET_DELAY,
                target_type=TargetType.LINK,
                target="compute->storage",
                start_sec=fault_start,
                duration_sec=fault_dur,
                params={"delay_ms": 150, "jitter_ms": 15},
            ),
        ),
        (
            "net_loss",
            FaultSpec(
                fault_class=FaultClass.NET_LOSS,
                target_type=TargetType.LINK,
                target="compute->storage",
                start_sec=fault_start,
                duration_sec=fault_dur,
                params={"loss_pct": 25.0},
            ),
        ),
        (
            "net_bw_cap",
            FaultSpec(
                fault_class=FaultClass.NET_BW_CAP,
                target_type=TargetType.LINK,
                target="compute->storage",
                start_sec=fault_start,
                duration_sec=fault_dur,
                params={"rate_kbit": 24, "burst_kb": 2},
            ),
        ),
        (
            "net_partition",
            FaultSpec(
                fault_class=FaultClass.NET_PARTITION,
                target_type=TargetType.LINK,
                target="compute->storage",
                start_sec=fault_start,
                duration_sec=fault_dur,
                params={},
            ),
        ),
        (
            "cpu_throttle",
            FaultSpec(
                fault_class=FaultClass.CPU_THROTTLE,
                target_type=TargetType.SERVICE,
                target="auth",
                start_sec=fault_start,
                duration_sec=fault_dur,
                params={"cpus": 0.02},
            ),
        ),
        (
            "service_pause",
            FaultSpec(
                fault_class=FaultClass.SERVICE_PAUSE,
                target_type=TargetType.SERVICE,
                target="storage",
                start_sec=fault_start,
                duration_sec=fault_dur,
                params={},
            ),
        ),
    ]

    for seed in seeds:
        configs.append(
            ExperimentConfig(
                experiment_id=f"s1-benign_spike-seed{seed}",
                seed=seed,
                duration_sec=duration_sec,
                warmup_sec=warmup,
                workload=WorkloadConfig(
                    profile=WorkloadProfile.BENIGN_SPIKE,
                    base_rps=12.0,
                    peak_rps=45.0,
                    spike_start_sec=13,
                    spike_duration_sec=6,
                    read_ratio=0.3,
                ),
                faults=[],
            )
        )
        for label, spec in fault_templates:
            configs.append(
                ExperimentConfig(
                    experiment_id=f"s1-{label}-seed{seed}",
                    seed=seed,
                    duration_sec=duration_sec,
                    warmup_sec=warmup,
                    workload=WorkloadConfig(
                        profile=WorkloadProfile.STEADY,
                        base_rps=15.0,
                        read_ratio=0.3,
                    ),
                    faults=[spec],
                )
            )
    return configs


def _fix_owner_for_unprivileged(path: Path) -> None:
    """When invoked via sudo, make experiment telemetry artifacts readable by SUDO_USER."""
    uid = os.environ.get("SUDO_UID")
    gid = os.environ.get("SUDO_GID")
    if uid and gid and path.exists():
        u, g = int(uid), int(gid)
        for p in [path, *path.rglob("*")]:
            with contextlib.suppress(OSError):
                os.chown(p, u, g)


def run_single_experiment(
    cfg: ExperimentConfig,
    artifacts_root: Path,
    base_url: str = "http://127.0.0.1:8080",
    ledger_path: Path = DEFAULT_LEDGER_PATH,
    dry_run: bool = False,
) -> ExperimentRunResult:
    """Run one reproducible experiment with isolated ground truth and offline scoring."""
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

    resources: list[ResourceSample] = []
    probes: list[LinkProbeSample] = []

    def _run_faults() -> None:
        if cfg.faults:
            run_fault_schedule(
                experiment_id=cfg.experiment_id,
                faults=cfg.faults,
                duration_sec=cfg.duration_sec,
                ledger_path=str(ledger_path),
                dry_run=dry_run,
            )

    def _run_poll() -> None:
        r, p = poll_loop(duration_sec=cfg.duration_sec, t0_mono=t0_mono, include_link_probes=True)
        resources.extend(r)
        probes.extend(p)

    fault_thread = threading.Thread(target=_run_faults, daemon=True)
    poll_thread = threading.Thread(target=_run_poll, daemon=True)
    fault_thread.start()
    poll_thread.start()

    lg_summary = asyncio.run(
        run_loadgen(
            base_url=base_url,
            workload=cfg.workload,
            seed=cfg.seed,
            duration_sec=cfg.duration_sec,
            output_jsonl=exp_dir / "loadgen_outcomes.jsonl",
        )
    )
    fault_thread.join(timeout=cfg.duration_sec + 10)
    poll_thread.join(timeout=cfg.duration_sec + 10)
    t_end_ns = time.time_ns()
    ledger.record_experiment_end(cfg.experiment_id, ended_ns=t_end_ns)

    # Filter spans strictly to this experiment's nanosecond window.
    all_spans = collect_compose_spans(since_iso=since_iso)
    spans = [s for s in all_spans if t_origin_ns <= s.start_ns <= t_end_ns]
    ticks = aggregate_1s_ticks(
        spans=spans,
        resources=resources,
        link_probes=probes,
        t_origin_ns=t_origin_ns,
        duration_sec=cfg.duration_sec,
    )
    store = TelemetryStore(telemetry_dir)
    store.write_spans(spans)
    store.write_metrics(ticks)
    _fix_owner_for_unprivileged(exp_dir)

    # Strictly isolated detection step: only reads MetricTicks.
    detector = RobustStatisticalDetector(cfg.experiment_id)
    alerts = detector.run_batch(store.load_metrics())
    save_alerts_jsonl(alerts, cp_dir / "alerts.jsonl")

    report = evaluate_experiment_dir(
        experiment_id=cfg.experiment_id,
        experiment_dir=exp_dir,
        duration_sec=cfg.duration_sec,
        warmup_sec=cfg.warmup_sec,
        t_origin_ns=t_origin_ns,
        ledger_path=ledger_path,
    )
    (exp_dir / "eval_report.json").write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    _fix_owner_for_unprivileged(exp_dir)

    fault_label = cfg.faults[0].fault_class.value if cfg.faults else "benign_spike"
    return ExperimentRunResult(
        config_id=cfg.experiment_id,
        fault_class=fault_label,
        seed=cfg.seed,
        loadgen=lg_summary,
        eval_report=report,
    )


def summarize_suite(results: list[ExperimentRunResult]) -> dict:
    """Aggregate Stage 1 metrics across fault classes and benign controls."""
    fault_runs = [r for r in results if r.eval_report.total_faults > 0]
    benign_runs = [r for r in results if r.eval_report.total_faults == 0]

    total_faults = sum(r.eval_report.total_faults for r in fault_runs)
    detected_faults = sum(r.eval_report.detected_faults for r in fault_runs)
    delays = [
        r.eval_report.median_detection_delay_sec
        for r in fault_runs
        if r.eval_report.median_detection_delay_sec is not None
    ]
    far_values = [r.eval_report.false_alarm_rate_per_min for r in results]
    completeness_values = [r.eval_report.telemetry_completeness for r in results]

    return {
        "total_runs": len(results),
        "fault_runs": len(fault_runs),
        "benign_runs": len(benign_runs),
        "overall_recall": round(detected_faults / max(1, total_faults), 4),
        "median_detection_delay_sec": round(sorted(delays)[len(delays) // 2], 3) if delays else None,
        "max_false_alarm_rate_per_min": max(far_values) if far_values else 0.0,
        "min_telemetry_completeness": min(completeness_values) if completeness_values else 0.0,
        "runs": [
            {
                "experiment_id": r.config_id,
                "fault_class": r.fault_class,
                "seed": r.seed,
                "p95_ms": r.loadgen.p95_ms,
                "error_5xx": r.loadgen.status_5xx,
                "completeness": r.eval_report.telemetry_completeness,
                "recall": r.eval_report.fault_recall,
                "delay_sec": r.eval_report.median_detection_delay_sec,
                "far_per_min": r.eval_report.false_alarm_rate_per_min,
            }
            for r in results
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Stage 1 live NEXUS benchmark suite")
    parser.add_argument("--suite", choices=["quick", "full"], default="quick")
    parser.add_argument("--out-dir", type=Path, default=Path("data/stage1_runs"))
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER_PATH)
    parser.add_argument("--recreate-between-runs", action="store_true")
    args = parser.parse_args()

    seeds = (42,) if args.suite == "quick" else (42, 43, 44)
    configs = build_stage1_configs(seeds=seeds)
    results: list[ExperimentRunResult] = []

    for idx, cfg in enumerate(configs, 1):
        if args.recreate_between_runs and idx > 1:
            subprocess.run(["docker", "compose", "restart"], check=True)
            subprocess.run(["docker", "compose", "up", "-d", "--wait"], check=True)
        print(f"[{idx}/{len(configs)}] Running {cfg.experiment_id} ({cfg.duration_sec}s)...", flush=True)
        res = run_single_experiment(cfg, artifacts_root=args.out_dir, ledger_path=args.ledger)
        results.append(res)
        print(
            f"  -> completeness={res.eval_report.telemetry_completeness:.3f} "
            f"recall={res.eval_report.fault_recall:.2f} "
            f"delay={res.eval_report.median_detection_delay_sec}s "
            f"far={res.eval_report.false_alarm_rate_per_min:.3f}/min "
            f"p95={res.loadgen.p95_ms:.1f}ms 5xx={res.loadgen.status_5xx}",
            flush=True,
        )

    summary = summarize_suite(results)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = args.out_dir / "stage1_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    _fix_owner_for_unprivileged(args.out_dir)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
