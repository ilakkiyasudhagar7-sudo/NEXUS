"""Stage 5 tests: lineage-guided Red Team efficiency vs random chaos & Blue-Team generalization."""

from __future__ import annotations

import random

from control_plane.hardening import BlueTeamHardener, default_blue_profile
from control_plane.topology import discover_dependency_graph
from eval.red_team import (
    LineageRedTeamSearcher,
    enumerate_candidate_scenarios,
    run_random_chaos_search,
    simulate_adversarial_episode,
)
from schemas.models import FaultClass, FaultSpec, SpanRecord, TargetType


def _richer_topology_spans() -> list[SpanRecord]:
    """6-service DAG where gateway->auth and gateway->compute->storage are critical paths,
    while gateway->analytics->archive is a low-weight async leaf path."""
    t0 = 1_700_000_000_000_000_000
    spans: list[SpanRecord] = []
    for i in range(20):
        tid = f"tr-{i}"
        spans.extend(
            [
                SpanRecord(trace_id=tid, span_id=f"gw-{i}", parent_span_id=None, service="gateway", endpoint="POST /work", status_code=200, start_ns=t0 + i, duration_ms=30.0),
                SpanRecord(trace_id=tid, span_id=f"au-{i}", parent_span_id=f"gw-{i}", service="auth", endpoint="POST /verify", status_code=200, start_ns=t0 + i, duration_ms=5.0),
                SpanRecord(trace_id=tid, span_id=f"cp-{i}", parent_span_id=f"gw-{i}", service="compute", endpoint="POST /process", status_code=200, start_ns=t0 + i, duration_ms=18.0),
                SpanRecord(trace_id=tid, span_id=f"st-{i}", parent_span_id=f"cp-{i}", service="storage", endpoint="POST /commit", status_code=200, start_ns=t0 + i, duration_ms=6.0),
            ]
        )
        if i % 5 == 0:
            # Rare side branch (weight 0.2) -> lower lineage criticality
            spans.extend(
                [
                    SpanRecord(trace_id=tid, span_id=f"an-{i}", parent_span_id=f"gw-{i}", service="analytics", endpoint="POST /log", status_code=200, start_ns=t0 + i, duration_ms=4.0),
                    SpanRecord(trace_id=tid, span_id=f"ar-{i}", parent_span_id=f"an-{i}", service="archive", endpoint="POST /put", status_code=200, start_ns=t0 + i, duration_ms=4.0),
                ]
            )
    return spans


def test_lineage_red_team_finds_more_critical_failures_and_blue_generalizes() -> None:
    graph = discover_dependency_graph(_richer_topology_spans())
    all_scenarios = enumerate_candidate_scenarios(graph)
    assert len(all_scenarios) >= 20

    # Strictly split train vs held-out unseen scenarios
    train_scenarios = [s for idx, s in enumerate(all_scenarios) if idx % 2 == 0]
    heldout_scenarios = [s for idx, s in enumerate(all_scenarios) if idx % 2 == 1]

    blue_init = default_blue_profile()
    rt = LineageRedTeamSearcher(graph, seed=42)
    rt_outcomes, rt_broken = rt.run_search(train_scenarios, blue_init, budget=24, violation_threshold=3.5)
    _, rand_broken = run_random_chaos_search(graph, train_scenarios, blue_init, budget=24, seed=42, violation_threshold=3.5)

    # Lineage-guided Red Team should discover more or equal critical scenarios (never worse)
    assert len(rt_broken) >= len(rand_broken)
    assert len(rt_broken) > 0

    # Harden Blue Team on training outcomes
    blue_hardened = BlueTeamHardener().harden(blue_init, rt_outcomes)
    assert blue_hardened.default_retries == 0
    assert blue_hardened.preemptive_cache_on_degrade is True

    # Evaluate on DISJOINT held-out test scenarios (including compound unseen fault combinations)
    extra_heldout = list(heldout_scenarios)
    extra_heldout[0] = extra_heldout[0].__class__(
        scenario_id="heldout-unseen-bw-plus-cpu",
        faults=(
            FaultSpec(fault_class=FaultClass.NET_BW_CAP, target_type=TargetType.LINK, target="compute->storage", start_sec=10, duration_sec=8, params={"rate_kbit": 32}),
            FaultSpec(fault_class=FaultClass.CPU_THROTTLE, target_type=TargetType.SERVICE, target="compute", start_sec=11, duration_sec=7, params={"cpus": 0.1}),
        ),
        lineage_criticality=5.0,
        includes_traffic_spike=True,
    )

    rng_pre = random.Random(999)
    rng_post = random.Random(999)
    pre_violations = [
        simulate_adversarial_episode(graph, sc, blue_init, rng_pre).slo_violation_area
        for sc in extra_heldout
    ]
    post_violations = [
        simulate_adversarial_episode(graph, sc, blue_hardened, rng_post).slo_violation_area
        for sc in extra_heldout
    ]

    mean_pre = sum(pre_violations) / len(pre_violations)
    mean_post = sum(post_violations) / len(post_violations)
    reduction = (mean_pre - mean_post) / mean_pre
    assert reduction >= 0.30, f"Expected >=30% held-out SLO reduction, got {reduction:.2%}"
