"""Offline Stage 1 evaluator scoring detector & telemetry against isolated ground truth."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from control_plane.detector import load_alerts_jsonl
from schemas.ledger import DEFAULT_LEDGER_PATH, GroundTruthLedger
from schemas.models import AnomalyAlert, GroundTruthEvent, MetricTick
from telemetry.store import TelemetryStore


@dataclass(frozen=True)
class Stage1EvalReport:
    experiment_id: str
    duration_sec: int
    warmup_sec: int
    telemetry_completeness: float
    total_faults: int
    detected_faults: int
    fault_recall: float
    median_detection_delay_sec: float | None
    max_detection_delay_sec: float | None
    false_alarm_seconds: int
    fault_free_minutes: float
    false_alarm_rate_per_min: float
    slo_breach_seconds: int


def compute_stage1_metrics(
    experiment_id: str,
    duration_sec: int,
    warmup_sec: int,
    t_origin_ns: int,
    events: list[GroundTruthEvent],
    ticks: list[MetricTick],
    alerts: list[AnomalyAlert],
    post_clear_grace_sec: int = 3,
    slo_p95_ms: float = 120.0,
    slo_error_rate: float = 0.05,
) -> Stage1EvalReport:
    """Evaluate telemetry completeness, fault recall, detection delay, and FAR."""
    services = {"gateway", "auth", "compute", "storage"}
    present_by_sec: dict[int, set[str]] = {}
    slo_breach_secs: set[int] = set()

    for t in ticks:
        if t.entity_type == "service" and t.entity_id in services:
            present_by_sec.setdefault(t.ts_sec, set()).add(t.entity_id)
        if t.entity_id == "gateway" and (t.p95_ms > slo_p95_ms or t.error_rate > slo_error_rate):
            slo_breach_secs.add(t.ts_sec)

    complete_secs = sum(
        1 for sec in range(duration_sec) if present_by_sec.get(sec, set()) == services
    )
    completeness = complete_secs / max(1, duration_sec)

    fault_windows: list[tuple[int, int]] = []
    delays: list[float] = []
    detected_count = 0

    anomalous_secs = sorted({a.ts_sec for a in alerts if a.is_anomalous})

    for ev in events:
        start_s = max(0, int((ev.t_inject_ns - t_origin_ns) // 1_000_000_000))
        end_ns = ev.t_clear_ns if ev.t_clear_ns is not None else (t_origin_ns + duration_sec * 1_000_000_000)
        end_s = max(start_s, int((end_ns - t_origin_ns) // 1_000_000_000))
        win_end = end_s + post_clear_grace_sec
        fault_windows.append((start_s, win_end))

        hits = [s for s in anomalous_secs if start_s <= s <= win_end]
        if hits:
            detected_count += 1
            delays.append(float(hits[0] - start_s))

    def _in_fault_window(sec: int) -> bool:
        return any(s <= sec <= e for s, e in fault_windows)

    # Evaluate false alarms only after warmup_sec and outside all fault windows.
    active_free_secs = [
        sec for sec in range(warmup_sec, duration_sec) if not _in_fault_window(sec)
    ]
    false_alarm_secs = [sec for sec in anomalous_secs if sec >= warmup_sec and not _in_fault_window(sec)]
    free_minutes = len(active_free_secs) / 60.0
    far_per_min = (len(false_alarm_secs) / free_minutes) if free_minutes > 0 else 0.0

    return Stage1EvalReport(
        experiment_id=experiment_id,
        duration_sec=duration_sec,
        warmup_sec=warmup_sec,
        telemetry_completeness=round(completeness, 4),
        total_faults=len(events),
        detected_faults=detected_count,
        fault_recall=round(detected_count / len(events), 4) if events else 1.0,
        median_detection_delay_sec=round(float(np.median(delays)), 3) if delays else None,
        max_detection_delay_sec=round(float(np.max(delays)), 3) if delays else None,
        false_alarm_seconds=len(false_alarm_secs),
        fault_free_minutes=round(free_minutes, 4),
        false_alarm_rate_per_min=round(far_per_min, 4),
        slo_breach_seconds=len(slo_breach_secs),
    )


def evaluate_experiment_dir(
    experiment_id: str,
    experiment_dir: str | Path,
    duration_sec: int,
    warmup_sec: int,
    t_origin_ns: int,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
) -> Stage1EvalReport:
    """Load isolated ground truth, telemetry Parquet, and alerts to score an experiment."""
    exp_dir = Path(experiment_dir)
    events = GroundTruthLedger(ledger_path).list_events(experiment_id)
    ticks = TelemetryStore(exp_dir / "telemetry").load_metrics()
    alerts = load_alerts_jsonl(exp_dir / "control_plane" / "alerts.jsonl")
    return compute_stage1_metrics(
        experiment_id=experiment_id,
        duration_sec=duration_sec,
        warmup_sec=warmup_sec,
        t_origin_ns=t_origin_ns,
        events=events,
        ticks=ticks,
        alerts=alerts,
    )
