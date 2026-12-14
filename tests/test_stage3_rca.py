"""Stage 3 tests: dynamic dependency discovery, causal RCA vs baselines, and abstention."""

from __future__ import annotations

from control_plane.rca import CausalGraphRCA, naive_max_anomaly_rca, naive_max_error_rca
from control_plane.topology import discover_dependency_graph
from eval.stage3_scorer import RCATrial, compute_topology_f1, evaluate_stage3_trials
from schemas.models import AnomalyAlert, MetricTick, SpanRecord


def _sample_spans() -> list[SpanRecord]:
    t0 = 1_700_000_000_000_000_000
    spans: list[SpanRecord] = []
    for i in range(10):
        tid = f"tr-{i}"
        spans.extend(
            [
                SpanRecord(trace_id=tid, span_id=f"gw-{i}", parent_span_id=None, service="gateway", endpoint="POST /work", status_code=200, start_ns=t0 + i * 1000, duration_ms=30.0),
                SpanRecord(trace_id=tid, span_id=f"au-{i}", parent_span_id=f"gw-{i}", service="auth", endpoint="POST /verify", status_code=200, start_ns=t0 + i * 1000 + 100, duration_ms=5.0),
                SpanRecord(trace_id=tid, span_id=f"cp-{i}", parent_span_id=f"gw-{i}", service="compute", endpoint="POST /process", status_code=200, start_ns=t0 + i * 1000 + 200, duration_ms=18.0),
                SpanRecord(trace_id=tid, span_id=f"st-{i}", parent_span_id=f"cp-{i}", service="storage", endpoint="POST /commit", status_code=200, start_ns=t0 + i * 1000 + 300, duration_ms=6.0),
            ]
        )
    return spans


def _tick(ts: int, eid: str, etype: str, rps: float, p95: float, err: float, rtt: float | None = None, drop: float | None = None) -> MetricTick:
    return MetricTick(
        ts_sec=ts,
        entity_id=eid,
        entity_type=etype,  # type: ignore[arg-type]
        rps=rps,
        error_rate=err,
        p50_ms=p95 * 0.6,
        p95_ms=p95,
        p99_ms=p95 * 1.2,
        inflight=1,
        cpu_pct=10.0,
        mem_mb=45.0,
        rtt_ms=rtt,
        packet_drop_pct=drop,
    )


def _baseline() -> list[MetricTick]:
    ticks: list[MetricTick] = []
    for ts in range(5):
        ticks.extend(
            [
                _tick(ts, "gateway", "service", 15.0, 35.0, 0.0),
                _tick(ts, "auth", "service", 15.0, 8.0, 0.0),
                _tick(ts, "compute", "service", 15.0, 20.0, 0.0),
                _tick(ts, "storage", "service", 15.0, 8.0, 0.0),
                _tick(ts, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
                _tick(ts, "gateway->compute", "link", 15.0, 20.0, 0.0, rtt=1.0, drop=0.0),
                _tick(ts, "compute->storage", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
            ]
        )
    return ticks


def test_dynamic_dependency_discovery_and_topology_f1() -> None:
    graph = discover_dependency_graph(_sample_spans())
    expected = {"gateway->auth", "gateway->compute", "compute->storage"}
    assert compute_topology_f1(graph, expected) == 1.0
    assert graph.ancestors("storage") == {"compute", "gateway"}
    assert graph.descendants("gateway") == {"auth", "compute", "storage"}


def test_causal_rca_beats_naive_baselines_and_abstains_on_unseen_ambiguous() -> None:
    graph = discover_dependency_graph(_sample_spans())
    base = _baseline()
    rca = CausalGraphRCA("exp-s3")
    trials: list[RCATrial] = []

    # Case 1: compute->storage net_delay (gateway & compute suffer upstream latency cascade!)
    inc_delay = [
        _tick(15, "gateway", "service", 15.0, 350.0, 0.0),
        _tick(15, "auth", "service", 15.0, 8.0, 0.0),
        _tick(15, "compute", "service", 15.0, 330.0, 0.0),
        _tick(15, "storage", "service", 15.0, 9.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 330.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 15.0, 9.0, 0.0, rtt=160.0, drop=0.0),
    ]
    al_delay = [
        AnomalyAlert(alert_id="a1", experiment_id="exp-s3", ts_sec=15, entity_id="gateway", signal="p95_ms", score=15.0, threshold=4.5, is_anomalous=True),
        AnomalyAlert(alert_id="a2", experiment_id="exp-s3", ts_sec=15, entity_id="compute", signal="p95_ms", score=14.0, threshold=4.5, is_anomalous=True),
        AnomalyAlert(alert_id="a3", experiment_id="exp-s3", ts_sec=15, entity_id="compute->storage", signal="rtt_ms", score=12.0, threshold=4.5, is_anomalous=True),
    ]
    d_delay = rca.diagnose(15, graph, base, inc_delay, al_delay)
    assert d_delay.top_cause == "compute->storage"
    assert d_delay.fault_domain == "link_network"
    assert d_delay.abstain is False
    trials.append(RCATrial("compute->storage", False, d_delay, naive_max_anomaly_rca(al_delay), naive_max_error_rca(inc_delay)))

    # Case 2: auth CPU throttle (gateway times out on auth; compute/storage starved)
    inc_cpu = [
        _tick(15, "gateway", "service", 15.0, 520.0, 0.85),
        _tick(15, "auth", "service", 15.0, 480.0, 0.1),
        _tick(15, "compute", "service", 1.0, 18.0, 0.0),
        _tick(15, "storage", "service", 1.0, 7.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 480.0, 0.1, rtt=1.2, drop=0.0),
        _tick(15, "gateway->compute", "link", 1.0, 18.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 1.0, 7.0, 0.0, rtt=1.0, drop=0.0),
    ]
    al_cpu = [
        AnomalyAlert(alert_id="b1", experiment_id="exp-s3", ts_sec=15, entity_id="gateway", signal="p95_ms", score=25.0, threshold=4.5, is_anomalous=True),
        AnomalyAlert(alert_id="b2", experiment_id="exp-s3", ts_sec=15, entity_id="auth", signal="p95_ms", score=40.0, threshold=4.5, is_anomalous=True),
    ]
    d_cpu = rca.diagnose(15, graph, base, inc_cpu, al_cpu)
    assert d_cpu.top_cause == "auth"
    assert d_cpu.fault_domain == "service_compute"
    assert d_cpu.abstain is False
    trials.append(RCATrial("auth", False, d_cpu, naive_max_anomaly_rca(al_cpu), naive_max_error_rca(inc_cpu)))

    # Case 3: Unseen / weak-evidence external DNS or silent corruption -> must ABSTAIN
    inc_unseen = [
        _tick(15, "gateway", "service", 15.0, 45.0, 0.04),
        _tick(15, "auth", "service", 15.0, 10.0, 0.0),
        _tick(15, "compute", "service", 15.0, 22.0, 0.0),
        _tick(15, "storage", "service", 15.0, 9.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 10.0, 0.0, rtt=1.2, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 22.0, 0.0, rtt=1.1, drop=0.0),
        _tick(15, "compute->storage", "link", 15.0, 9.0, 0.0, rtt=1.1, drop=0.0),
    ]
    d_unseen = rca.diagnose(15, graph, base, inc_unseen, [])
    assert d_unseen.abstain is True
    assert d_unseen.fault_domain == "unknown"
    trials.append(RCATrial("external_dns", True, d_unseen, "gateway", "gateway"))

    report = evaluate_stage3_trials(trials)
    assert report.causal_ac_at_1 == 1.0
    assert report.causal_ac_at_3 == 1.0
    assert report.unseen_abstention_rate == 1.0
    assert report.causal_ac_at_1 > report.naive_error_ac_at_1
    assert report.causal_ac_at_1 > report.naive_anomaly_ac_at_1


def test_causal_rca_separates_net_partition_from_service_pause() -> None:
    graph = discover_dependency_graph(_sample_spans())
    base = _baseline()
    rca = CausalGraphRCA("exp-sep")

    # 1. net_partition on compute->storage: link drop=100% AND storage rps=0
    inc_part = [
        _tick(15, "gateway", "service", 15.0, 2000.0, 1.0),
        _tick(15, "auth", "service", 15.0, 8.0, 0.0),
        _tick(15, "compute", "service", 15.0, 1800.0, 1.0),
        _tick(15, "storage", "service", 0.0, 0.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 1800.0, 1.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 0.0, 0.0, 0.0, rtt=600.0, drop=100.0),
    ]
    d_part = rca.diagnose(15, graph, base, inc_part)
    assert d_part.top_cause == "compute->storage"
    assert d_part.fault_domain == "link_network"

    # 2. service_pause on storage: TCP SYN-ACK still responds (drop=0%), storage spans=0
    inc_pause = [
        _tick(15, "gateway", "service", 15.0, 2000.0, 1.0),
        _tick(15, "auth", "service", 15.0, 8.0, 0.0),
        _tick(15, "compute", "service", 15.0, 1800.0, 1.0),
        _tick(15, "storage", "service", 0.0, 0.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 1800.0, 1.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 0.0, 0.0, 0.0, rtt=1.0, drop=0.0),
    ]
    d_pause = rca.diagnose(15, graph, base, inc_pause)
    assert d_pause.top_cause == "storage"
    assert d_pause.fault_domain == "service_hang"


def test_causal_rca_detects_mid_tier_service_hang_with_flat_latency() -> None:
    graph = discover_dependency_graph(_sample_spans())
    base: list[MetricTick] = []
    for ts in range(5):
        base.extend(
            [
                _tick(ts, "gateway", "service", 16.0, 35.0, 0.0),
                _tick(ts, "auth", "service", 16.0, 8.0, 0.0),
                _tick(ts, "compute", "service", 16.0, 13.0, 0.0),
                _tick(ts, "storage", "service", 16.0, 6.0, 0.0),
                _tick(ts, "gateway->auth", "link", 16.0, 8.0, 0.0, rtt=1.5, drop=0.0),
                _tick(ts, "gateway->compute", "link", 16.0, 13.0, 0.0, rtt=1.5, drop=0.0),
                _tick(ts, "compute->storage", "link", 16.0, 6.0, 0.0, rtt=1.5, drop=0.0),
            ]
        )

    # Mid-tier 'compute' hangs: rps drops to 0.0 while p95 remains flat at baseline 13.0 ms,
    # incoming link stays healthy (rtt=1.5 ms, drop=0%), and parent 'gateway' sees +140 ms & err=0.55.
    inc_hang = [
        _tick(15, "gateway", "service", 16.0, 175.0, 0.55),
        _tick(15, "auth", "service", 16.0, 8.0, 0.0),
        _tick(15, "compute", "service", 0.0, 13.0, 0.0),
        _tick(15, "storage", "service", 0.0, 6.0, 0.0),
        _tick(15, "gateway->auth", "link", 16.0, 8.0, 0.0, rtt=1.5, drop=0.0),
        _tick(15, "gateway->compute", "link", 0.0, 13.0, 0.0, rtt=1.5, drop=0.0),
        _tick(15, "compute->storage", "link", 0.0, 6.0, 0.0, rtt=1.5, drop=0.0),
    ]
    d_hang = CausalGraphRCA("exp-mid-hang").diagnose(15, graph, base, inc_hang)
    assert d_hang.top_cause == "compute"
    assert d_hang.fault_domain == "service_hang"
    assert d_hang.abstain is False
