"""Tests for Stage 1 benchmark suite builder and summary aggregation."""

from __future__ import annotations

from eval.run_stage1 import ExperimentRunResult, build_stage1_configs, summarize_suite
from eval.scorer import Stage1EvalReport
from loadgen.runner import LoadgenSummary


def test_build_stage1_configs_covers_six_faults_plus_benign_spike() -> None:
    cfgs = build_stage1_configs(seeds=(42, 43))
    assert len(cfgs) == 14  # (1 benign + 6 fault classes) * 2 seeds
    fault_classes = {c.faults[0].fault_class.value for c in cfgs if c.faults}
    assert fault_classes == {
        "net_delay",
        "net_loss",
        "net_bw_cap",
        "net_partition",
        "cpu_throttle",
        "service_pause",
    }


def test_summarize_suite_computes_aggregate_metrics() -> None:
    lg = LoadgenSummary(
        total_requests=100,
        ok_2xx=95,
        status_4xx=0,
        status_5xx=5,
        transport_errors=0,
        elapsed_sec=10.0,
        achieved_rps=10.0,
        p50_ms=30.0,
        p95_ms=80.0,
        p99_ms=120.0,
        max_ms=150.0,
        status_counts={200: 95, 503: 5},
        per_second_rps={0: 10},
    )
    r1 = ExperimentRunResult(
        config_id="exp-fault",
        fault_class="net_delay",
        seed=42,
        loadgen=lg,
        eval_report=Stage1EvalReport(
            experiment_id="exp-fault",
            duration_sec=26,
            warmup_sec=10,
            telemetry_completeness=1.0,
            total_faults=1,
            detected_faults=1,
            fault_recall=1.0,
            median_detection_delay_sec=1.0,
            max_detection_delay_sec=1.0,
            false_alarm_seconds=0,
            fault_free_minutes=0.2,
            false_alarm_rate_per_min=0.0,
            slo_breach_seconds=8,
        ),
    )
    r2 = ExperimentRunResult(
        config_id="exp-benign",
        fault_class="benign_spike",
        seed=42,
        loadgen=lg,
        eval_report=Stage1EvalReport(
            experiment_id="exp-benign",
            duration_sec=26,
            warmup_sec=10,
            telemetry_completeness=1.0,
            total_faults=0,
            detected_faults=0,
            fault_recall=1.0,
            median_detection_delay_sec=None,
            max_detection_delay_sec=None,
            false_alarm_seconds=0,
            fault_free_minutes=0.2667,
            false_alarm_rate_per_min=0.0,
            slo_breach_seconds=0,
        ),
    )
    summary = summarize_suite([r1, r2])
    assert summary["total_runs"] == 2
    assert summary["overall_recall"] == 1.0
    assert summary["median_detection_delay_sec"] == 1.0
    assert summary["max_false_alarm_rate_per_min"] == 0.0
    assert summary["min_telemetry_completeness"] == 1.0
