"""Tests for Stage 1 anomaly detector (benign spike robustness + fault detection) and evaluator."""

from __future__ import annotations

from pathlib import Path

from control_plane.detector import RobustStatisticalDetector, load_alerts_jsonl, save_alerts_jsonl
from eval.scorer import evaluate_experiment_dir
from schemas.ledger import GroundTruthLedger
from schemas.models import (
    ExperimentConfig,
    FaultClass,
    GroundTruthEvent,
    MetricTick,
    TargetType,
    WorkloadConfig,
    WorkloadProfile,
)
from telemetry.store import TelemetryStore


def _make_tick(
    ts: int,
    entity_id: str,
    entity_type: str = "service",
    rps: float = 15.0,
    p95: float = 35.0,
    err: float = 0.0,
    cpu: float = 10.0,
    rtt: float | None = None,
    drop: float | None = None,
) -> MetricTick:
    return MetricTick(
        ts_sec=ts,
        entity_id=entity_id,
        entity_type=entity_type,  # type: ignore[arg-type]
        rps=rps,
        error_rate=err,
        p50_ms=p95 * 0.6,
        p95_ms=p95,
        p99_ms=p95 * 1.3,
        inflight=1,
        cpu_pct=cpu,
        mem_mb=45.0,
        rtt_ms=rtt,
        packet_drop_pct=drop,
    )


def test_detector_ignores_benign_traffic_spike_and_catches_real_fault() -> None:
    ticks: list[MetricTick] = []
    for ts in range(40):
        # Benign traffic spike at t=15..22: 4x RPS & CPU, normal p95 & 0% errors.
        if 15 <= ts < 22:
            rps, cpu, p95, err, rtt = 60.0, 42.0, 40.0, 0.0, 0.7
        # Real fault at t=28..36: compute->storage net_delay + downstream p95 surge.
        elif 28 <= ts < 36:
            rps, cpu, p95, err, rtt = 15.0, 12.0, 220.0, 0.12, 160.0
        else:
            rps, cpu, p95, err, rtt = 15.0, 10.0, 35.0, 0.0, 0.6

        for svc in ("gateway", "auth", "compute", "storage"):
            svc_p95 = p95 if (28 <= ts < 36 and svc in {"gateway", "compute"}) else 35.0
            svc_err = err if (28 <= ts < 36 and svc in {"gateway", "compute"}) else 0.0
            ticks.append(_make_tick(ts, svc, "service", rps=rps, p95=svc_p95, err=svc_err, cpu=cpu))
        ticks.append(_make_tick(ts, "compute->storage", "link", rps=rps, p95=p95, err=err, rtt=rtt, drop=0.0))

    detector = RobustStatisticalDetector("exp-benign-vs-fault")
    alerts = detector.run_batch(ticks)
    alert_secs = {a.ts_sec for a in alerts}

    # Zero false alarms during warmup or benign spike (t=0..27)
    assert all(s >= 28 for s in alert_secs), f"Unexpected false alarms at {sorted(alert_secs)}"
    # Detects within 1 second of fault onset and continues alerting (no baseline poisoning)
    assert 28 in alert_secs
    assert len([s for s in alert_secs if 28 <= s < 36]) >= 6


def test_detector_no_ghost_tail_alerts_after_single_transient_drop() -> None:
    ticks: list[MetricTick] = []
    for ts in range(20):
        drop = 100.0 if ts == 10 else 0.0
        rtt = 120.0 if ts == 10 else 0.6
        ticks.append(_make_tick(ts, "compute->storage", "link", rps=15.0, p95=30.0, rtt=rtt, drop=drop))
    alerts = RobustStatisticalDetector("exp-ghost").run_batch(ticks)
    alert_secs = sorted({a.ts_sec for a in alerts})
    # Only ts=10 should trigger; ts=11..19 (where raw drop=0.0, rtt=0.6) must NOT fire ghost EWMA alerts.
    assert alert_secs == [10], f"Ghost tail alerts detected: {alert_secs}"


def test_end_to_end_stage1_evaluator_with_isolated_ledger(tmp_path: Path) -> None:
    t0 = 1_700_000_000_000_000_000
    exp_id = "eval-e2e-1"
    ledger_path = tmp_path / "gt" / "ledger.db"
    exp_dir = tmp_path / "exp"

    ledger = GroundTruthLedger(ledger_path)
    cfg = ExperimentConfig(
        experiment_id=exp_id,
        seed=42,
        duration_sec=30,
        warmup_sec=8,
        workload=WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=15.0),
    )
    ledger.record_experiment_start(cfg, started_ns=t0)
    ledger.record_fault_inject(
        GroundTruthEvent(
            event_id="ev-1",
            experiment_id=exp_id,
            fault_class=FaultClass.NET_DELAY,
            target_type=TargetType.LINK,
            target_id="compute->storage",
            params={"delay_ms": 150},
            t_inject_ns=t0 + 15 * 1_000_000_000,
        )
    )
    ledger.record_fault_clear("ev-1", t_clear_ns=t0 + 23 * 1_000_000_000, cleaned_up=True)

    ticks: list[MetricTick] = []
    for ts in range(30):
        in_fault = 15 <= ts < 23
        for svc in ("gateway", "auth", "compute", "storage"):
            p95 = 210.0 if (in_fault and svc in {"gateway", "compute"}) else 35.0
            ticks.append(_make_tick(ts, svc, "service", rps=15.0, p95=p95, err=0.0))
        ticks.append(
            _make_tick(
                ts,
                "compute->storage",
                "link",
                rps=15.0,
                p95=210.0 if in_fault else 20.0,
                rtt=155.0 if in_fault else 0.5,
                drop=0.0,
            )
        )

    TelemetryStore(exp_dir / "telemetry").write_metrics(ticks)
    alerts = RobustStatisticalDetector(exp_id).run_batch(ticks)
    save_alerts_jsonl(alerts, exp_dir / "control_plane" / "alerts.jsonl")
    assert len(load_alerts_jsonl(exp_dir / "control_plane" / "alerts.jsonl")) == len(alerts)

    report = evaluate_experiment_dir(
        experiment_id=exp_id,
        experiment_dir=exp_dir,
        duration_sec=30,
        warmup_sec=8,
        t_origin_ns=t0,
        ledger_path=ledger_path,
    )
    assert report.telemetry_completeness == 1.0
    assert report.total_faults == 1
    assert report.detected_faults == 1
    assert report.fault_recall == 1.0
    assert report.median_detection_delay_sec == 0.0
    assert report.false_alarm_rate_per_min == 0.0
    assert report.slo_breach_seconds == 8
