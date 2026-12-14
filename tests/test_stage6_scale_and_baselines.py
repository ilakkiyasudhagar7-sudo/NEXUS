"""Stage 6 tests: 20-50 service scale, baseline B0-B3 vs NEXUS_full, and runtime budget."""

from __future__ import annotations

from pathlib import Path

from control_plane.hardening import BlueTeamHardener, default_blue_profile
from control_plane.nexus_controller import ControllerMode, NexusClosedLoopController
from control_plane.remediation_loop import LoopConfig
from eval.red_team import LineageRedTeamSearcher, enumerate_candidate_scenarios
from eval.scale_benchmark import (
    _make_actuator,
    _SimulatedEnvironment,
    build_scale_scenarios,
    build_scale_topology,
    run_stage6_benchmark,
)
from schemas.models import ActionType


def test_scale_topology_discovers_20_and_50_service_dags() -> None:
    g20, _ = build_scale_topology(20, seed=42)
    g50, _ = build_scale_topology(50, seed=42)
    assert len(g20.nodes) == 20
    assert len(g50.nodes) == 50
    assert len(g50.edges) >= 50
    assert "gateway" in g50.nodes


def test_stage6_nexus_outperforms_baselines_within_cycle_budget(tmp_path: Path) -> None:
    out_file = tmp_path / "stage6_results.json"
    payload = run_stage6_benchmark(service_counts=(20, 50), seed=42, out_json=out_file)
    assert out_file.exists()

    by_key = {(s["num_services"], s["mode"]): s for s in payload["summaries"]}

    for n in (20, 50):
        b0 = by_key[(n, "B0_passive")]
        b1 = by_key[(n, "B1_static_runbook")]
        b2 = by_key[(n, "B2_symptom_ml")]
        b3 = by_key[(n, "B3_rca_no_twin")]
        nx = by_key[(n, "NEXUS_full")]

        assert b0["recovery_success_rate"] == 0.0
        # Full NEXUS outperforms baselines and maintains twin safety & cycle budget
        assert nx["rca_ac_at_1"] >= 0.75, f"N={n} AC@1 too low: {nx}"
        assert nx["recovery_success_rate"] >= 0.75, f"N={n} recovery too low: {nx}"
        assert nx["recovery_success_rate"] >= max(b1["recovery_success_rate"], b2["recovery_success_rate"])
        assert nx["collateral_harm_rate"] <= b2["collateral_harm_rate"]
        assert nx["collateral_harm_rate"] <= b3["collateral_harm_rate"]
        assert nx["unnecessary_intervention_rate"] == 0.0
        assert nx["abstain_precision"] == 1.0
        # Stage 6 requirement: per-cycle closed-loop time <= 3.0s (3000 ms) at 50 services
        assert nx["max_cycle_ms"] < 3000.0
        assert nx["p95_cycle_ms"] < 500.0


def test_stage6_nexus_restarts_hung_services_and_restores_throughput() -> None:
    train_graph, _ = build_scale_topology(num_services=20, seed=142)
    rt = LineageRedTeamSearcher(train_graph, seed=42)
    cands = enumerate_candidate_scenarios(train_graph)[:30]
    outcomes, _ = rt.run_search(cands, default_blue_profile(), budget=20)
    hardened_profile = BlueTeamHardener().harden(default_blue_profile(), outcomes)
    assert hardened_profile.twin_config.collateral_cap == 0.17

    g20, spans = build_scale_topology(20, seed=42)
    scenarios = build_scale_scenarios(g20, seed=42)
    for idx, sc in enumerate(scenarios):
        if sc.category != "service_hang":
            continue
        hung_target = sc.root_causes[0]
        env = _SimulatedEnvironment(graph=g20, scenario=sc, seed=42 + idx * 17)
        ctrl = NexusClosedLoopController(
            experiment_id=f"reg-{sc.scenario_id}",
            actuator=_make_actuator(env),
            mode=ControllerMode.NEXUS_FULL,
            loop_cfg=LoopConfig(pre_window_sec=2, settle_sec=2, verify_window_sec=2, cooldown_sec=3),
            profile=hardened_profile,
            baseline_window_sec=8,
            graph=g20,
        )
        ctrl.ingest_spans(spans)

        executed_restarts: list[str] = []
        post_rps: list[float] = []
        for ts in range(sc.duration_sec):
            ticks = env.emit_ticks(ts)
            rep = ctrl.step(ts_sec=ts, ticks_at_ts=ticks)
            for rec in rep.audit_records:
                if rec.state == "executed" and rec.action_type == ActionType.RESTART_SERVICE:
                    executed_restarts.append(rec.target)
            if executed_restarts and ts <= sc.fault_end_sec:
                rc_tick = next(t for t in ticks if t.entity_id == hung_target)
                post_rps.append(rc_tick.rps)

        assert hung_target in executed_restarts, f"{sc.scenario_id} did not restart {hung_target}: {ctrl.loop.audit_log}"
        assert hung_target in env.restarted_targets
        assert any(r > 0.0 for r in post_rps), f"{sc.scenario_id} {hung_target} throughput remained 0.0"
