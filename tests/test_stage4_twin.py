"""Stage 4 tests: counterfactual digital twin, risk-aware gating, and sim-to-real fidelity."""

from __future__ import annotations

from control_plane.digital_twin import CounterfactualDigitalTwin, TwinConfig, calibrate_twin_state
from control_plane.rca import CausalGraphRCA
from control_plane.topology import discover_dependency_graph
from eval.stage4_scorer import SimToRealSample, evaluate_twin_fidelity
from schemas.models import ActionType, RemediationAction
from tests.test_stage3_rca import _baseline, _sample_spans, _tick


def test_twin_rejects_harmful_restart_on_link_fault_and_picks_safe_mitigation() -> None:
    graph = discover_dependency_graph(_sample_spans())
    base = _baseline()
    inc_delay = [
        _tick(15, "gateway", "service", 15.0, 350.0, 0.0),
        _tick(15, "auth", "service", 15.0, 8.0, 0.0),
        _tick(15, "compute", "service", 15.0, 330.0, 0.0),
        _tick(15, "storage", "service", 15.0, 9.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 330.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 15.0, 9.0, 0.0, rtt=160.0, drop=0.0),
    ]
    diag = CausalGraphRCA("exp-s4").diagnose(15, graph, base, inc_delay)
    assert diag.top_cause == "compute->storage"

    twin = CounterfactualDigitalTwin()
    chosen, predictions = twin.select_action(graph, base, inc_delay, diag)
    # Restarting storage on a link delay must be rejected by the twin gate
    restart_pred = [p for p in predictions if p.action_type == ActionType.RESTART_SERVICE][0]
    assert restart_pred.approved is False
    assert chosen.action_type in {ActionType.ENABLE_CACHE_FALLBACK, ActionType.TUNE_TIMEOUTS}


def test_twin_abstains_when_rca_abstains() -> None:
    graph = discover_dependency_graph(_sample_spans())
    base = _baseline()
    inc_unseen = [
        _tick(15, "gateway", "service", 15.0, 45.0, 0.04),
        _tick(15, "auth", "service", 15.0, 10.0, 0.0),
        _tick(15, "compute", "service", 15.0, 22.0, 0.0),
        _tick(15, "storage", "service", 15.0, 9.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 10.0, 0.0, rtt=1.2, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 22.0, 0.0, rtt=1.1, drop=0.0),
        _tick(15, "compute->storage", "link", 15.0, 9.0, 0.0, rtt=1.1, drop=0.0),
    ]
    diag = CausalGraphRCA("exp-s4-abstain").diagnose(15, graph, base, inc_unseen)
    assert diag.abstain is True

    chosen, preds = CounterfactualDigitalTwin().select_action(graph, base, inc_unseen, diag)
    assert chosen.action_type == ActionType.ABSTAIN
    assert preds == []


def test_sim_to_real_evaluator_and_cpu_throttle_recovery_prediction() -> None:
    graph = discover_dependency_graph(_sample_spans())
    base = _baseline()
    inc_cpu = [
        _tick(15, "gateway", "service", 15.0, 520.0, 0.85),
        _tick(15, "auth", "service", 15.0, 480.0, 0.1),
        _tick(15, "compute", "service", 1.0, 18.0, 0.0),
        _tick(15, "storage", "service", 1.0, 7.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 480.0, 0.1, rtt=1.2, drop=0.0),
        _tick(15, "gateway->compute", "link", 1.0, 18.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 1.0, 7.0, 0.0, rtt=1.0, drop=0.0),
    ]
    diag = CausalGraphRCA("exp-s4-cpu").diagnose(15, graph, base, inc_cpu)
    twin = CounterfactualDigitalTwin()
    state = calibrate_twin_state(base, inc_cpu)

    pred_good = twin.simulate_action(
        graph,
        state,
        diag,
        RemediationAction(action_id="g1", action_type=ActionType.RESTORE_CPU_QUOTA, target="auth", params={"cpus": 0.75}),
    )
    pred_bad = twin.simulate_action(
        graph,
        state,
        diag,
        RemediationAction(action_id="b1", action_type=ActionType.RESTART_SERVICE, target="auth", params={}),
    )
    assert pred_good.approved is True
    assert pred_bad.approved is False

    report = evaluate_twin_fidelity(
        [
            SimToRealSample(pred_good, pre_p95_ms=520.0, actual_post_p95_ms=42.0, pre_error_rate=0.85, actual_post_error_rate=0.0),
            SimToRealSample(pred_bad, pre_p95_ms=520.0, actual_post_p95_ms=650.0, pre_error_rate=0.85, actual_post_error_rate=0.95),
        ]
    )
    assert report.directional_agreement == 1.0
    assert report.p95_mape <= 0.20
    assert report.twin_rejected_harmful_count == 1


def test_hardened_twin_approves_restart_only_on_matching_service_hang() -> None:
    graph = discover_dependency_graph(_sample_spans())
    # storage has ancestors {"gateway", "compute"} -> blast = 3
    assert len(graph.ancestors("storage")) + 1 >= 3
    base = _baseline()
    inc_pause = [
        _tick(15, "gateway", "service", 15.0, 220.0, 0.55),
        _tick(15, "auth", "service", 15.0, 8.0, 0.0),
        _tick(15, "compute", "service", 15.0, 200.0, 0.55),
        _tick(15, "storage", "service", 0.0, 0.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 200.0, 0.55, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 0.0, 0.0, 0.0, rtt=1.0, drop=0.0),
    ]
    diag = CausalGraphRCA("exp-s4-hardened-hang").diagnose(15, graph, base, inc_pause)
    assert diag.top_cause == "storage"
    assert diag.fault_domain == "service_hang"

    hardened_cfg = TwinConfig(
        collateral_cap=0.17,
        min_utility_margin=0.05,
        uncertainty_penalty_weight=0.45,
    )
    twin = CounterfactualDigitalTwin(config=hardened_cfg)
    chosen, predictions = twin.select_action(graph, base, inc_pause, diag)

    restart_pred = next(p for p in predictions if p.action_type == ActionType.RESTART_SERVICE)
    cache_pred = next(p for p in predictions if p.action_type == ActionType.ENABLE_CACHE_FALLBACK)
    assert restart_pred.approved is True
    assert restart_pred.predicted_collateral <= hardened_cfg.collateral_cap
    assert restart_pred.expected_utility > cache_pred.expected_utility
    assert chosen.action_type == ActionType.RESTART_SERVICE
    assert chosen.target == "storage"

    # Wrong target (target != cause) under service_hang must still be rejected
    state = calibrate_twin_state(base, inc_pause)
    wrong_target_pred = twin.simulate_action(
        graph,
        state,
        diag,
        RemediationAction(action_id="wt", action_type=ActionType.RESTART_SERVICE, target="compute", params={}),
    )
    assert wrong_target_pred.approved is False

    # Wrong domain (link_network) under the same hardened cap must also be rejected
    inc_delay = [
        _tick(15, "gateway", "service", 15.0, 350.0, 0.0),
        _tick(15, "auth", "service", 15.0, 8.0, 0.0),
        _tick(15, "compute", "service", 15.0, 330.0, 0.0),
        _tick(15, "storage", "service", 15.0, 9.0, 0.0),
        _tick(15, "gateway->auth", "link", 15.0, 8.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "gateway->compute", "link", 15.0, 330.0, 0.0, rtt=1.0, drop=0.0),
        _tick(15, "compute->storage", "link", 15.0, 9.0, 0.0, rtt=160.0, drop=0.0),
    ]
    diag_link = CausalGraphRCA("exp-s4-hardened-link").diagnose(15, graph, base, inc_delay)
    wrong_domain_pred = twin.simulate_action(
        graph,
        calibrate_twin_state(base, inc_delay),
        diag_link,
        RemediationAction(action_id="wd", action_type=ActionType.RESTART_SERVICE, target="storage", params={}),
    )
    assert wrong_domain_pred.approved is False
