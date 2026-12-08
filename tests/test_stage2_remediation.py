"""Stage 2 tests: actuator snapshots, wrong-action rollback, zero oscillation, and MTTR."""

from __future__ import annotations

from typing import Any

from control_plane.actuator import Actuator
from control_plane.remediation_loop import LoopConfig, LoopState, RemediationLoop
from control_plane.verifier import verify_remediation
from eval.stage2_scorer import compute_stage2_metrics
from schemas.models import (
    ActionType,
    AnomalyAlert,
    FaultClass,
    GroundTruthEvent,
    MetricTick,
    RemediationAction,
    TargetType,
)
from tests.test_fault_injector import FakeRunner


class FakePolicyTransport:
    def __init__(self) -> None:
        self.gateway_policy: dict[str, Any] = {
            "max_rps": None,
            "auth_timeout_ms": 500.0,
            "compute_timeout_ms": 1200.0,
            "retries": 1,
            "circuit_breaker_open": False,
            "read_cache_fallback": False,
        }
        self.compute_policy: dict[str, Any] = {"storage_timeout_ms": 700.0, "retries": 1}
        self.history: list[dict[str, Any]] = []

    def get_policy(self) -> dict[str, Any]:
        return dict(self.gateway_policy)

    def set_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        self.gateway_policy = dict(policy)
        self.history.append({"gateway": dict(policy)})
        return dict(self.gateway_policy)

    def set_compute_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        self.compute_policy = dict(policy)
        self.history.append({"compute": dict(policy)})
        return dict(self.compute_policy)


def _ticks(ts: int, gw_p95: float, gw_err: float, auth_p95: float = 15.0, comp_p95: float = 25.0) -> list[MetricTick]:
    return [
        MetricTick(
            ts_sec=ts, entity_id="gateway", entity_type="service",
            rps=15.0, error_rate=gw_err, p50_ms=gw_p95 * 0.6, p95_ms=gw_p95, p99_ms=gw_p95 * 1.2,
            inflight=1, cpu_pct=10.0, mem_mb=46.0,
        ),
        MetricTick(
            ts_sec=ts, entity_id="auth", entity_type="service",
            rps=15.0, error_rate=0.0, p50_ms=auth_p95 * 0.6, p95_ms=auth_p95, p99_ms=auth_p95 * 1.2,
            inflight=1, cpu_pct=8.0, mem_mb=45.0,
        ),
        MetricTick(
            ts_sec=ts, entity_id="compute", entity_type="service",
            rps=15.0, error_rate=0.0, p50_ms=comp_p95 * 0.6, p95_ms=comp_p95, p99_ms=comp_p95 * 1.2,
            inflight=1, cpu_pct=10.0, mem_mb=45.0,
        ),
        MetricTick(
            ts_sec=ts, entity_id="storage", entity_type="service",
            rps=15.0, error_rate=0.0, p50_ms=10.0, p95_ms=15.0, p99_ms=20.0,
            inflight=1, cpu_pct=5.0, mem_mb=45.0,
        ),
    ]


def _alert(ts: int, entity: str = "gateway", signal: str = "p95_ms") -> AnomalyAlert:
    return AnomalyAlert(
        alert_id=f"al-{ts}",
        experiment_id="exp-s2",
        ts_sec=ts,
        entity_id=entity,
        signal=signal,
        score=8.0,
        threshold=4.5,
        is_anomalous=True,
    )


def test_actuator_snapshot_and_rollback() -> None:
    transport = FakePolicyTransport()
    runner = FakeRunner()
    act = Actuator(policy_client=transport, runner=runner)

    h1 = act.execute(
        RemediationAction(
            action_id="a1",
            action_type=ActionType.ENABLE_CACHE_FALLBACK,
            target="gateway",
            params={"enabled": True},
        )
    )
    assert transport.gateway_policy["read_cache_fallback"] is True
    assert act.rollback(h1) is True
    assert transport.gateway_policy["read_cache_fallback"] is False
    # Idempotent second rollback
    assert act.rollback(h1) is False

    h2 = act.execute(
        RemediationAction(
            action_id="a2",
            action_type=ActionType.RESTORE_CPU_QUOTA,
            target="auth",
            params={"cpus": 1.0},
        )
    )
    assert any("docker update --cpus 1.0 nexus-auth" in " ".join(c) for c in runner.calls)
    assert act.rollback(h2) is True
    assert any("docker update --cpus 0.75 nexus-auth" in " ".join(c) for c in runner.calls)


def test_verifier_catches_collateral_damage_and_triggers_rollback() -> None:
    pre = _ticks(10, gw_p95=250.0, gw_err=0.10, comp_p95=25.0)
    # Gateway improved slightly, but compute (non-target) spiked to 350ms -> collateral damage!
    post = _ticks(14, gw_p95=110.0, gw_err=0.02, comp_p95=350.0)
    res = verify_remediation(pre_ticks=pre, post_ticks=post, target_service="auth")
    assert res.recovered is False
    assert res.should_rollback is True
    assert "collateral_damage:compute" in res.reason


def test_wrong_action_automatic_rollback_and_zero_oscillation() -> None:
    transport = FakePolicyTransport()
    act = Actuator(policy_client=transport, runner=FakeRunner())

    # Intentionally choose an ineffective/harmful action on persistent outage
    def wrong_selector(ts: int, _recent: list[MetricTick], _alerts: list[AnomalyAlert]) -> RemediationAction:
        return RemediationAction(
            action_id=f"wrong-{ts}",
            action_type=ActionType.SHED_LOAD,
            target="gateway",
            params={"max_rps": 5.0},
            reason="adversarial_wrong_action",
        )

    loop = RemediationLoop(
        experiment_id="exp-wrong",
        actuator=act,
        selector=wrong_selector,
        cfg=LoopConfig(pre_window_sec=2, settle_sec=2, verify_window_sec=2, cooldown_sec=3),
    )

    for ts in range(15):
        if ts < 5:
            tk = _ticks(ts, gw_p95=35.0, gw_err=0.0)
            al = []
        else:
            # Fault does NOT improve despite SHED_LOAD (in fact error worsens at ts=7..10)
            err = 0.20 if ts < 7 else 0.35
            tk = _ticks(ts, gw_p95=300.0, gw_err=err)
            al = [_alert(ts)]
        loop.step(ts, tk, al)

    rolled_back = [r for r in loop.audit_log if r.rolled_back]
    assert len(rolled_back) == 1
    assert transport.gateway_policy["max_rps"] is None  # Rolled back cleanly!
    # Check cooldown blocked overlapping actions AND failed action was banned from immediate retry
    assert any(r.state == "blocked_cooldown" for r in loop.audit_log)
    assert any("banned_after_rollback" in r.notes for r in loop.audit_log)


def test_successful_recovery_and_stage2_mttr_scoring() -> None:
    transport = FakePolicyTransport()
    act = Actuator(policy_client=transport, runner=FakeRunner())
    loop = RemediationLoop(
        experiment_id="exp-rec",
        actuator=act,
        cfg=LoopConfig(pre_window_sec=2, settle_sec=2, verify_window_sec=2, cooldown_sec=3),
    )

    t0 = 1_700_000_000_000_000_000
    all_ticks: list[MetricTick] = []
    for ts in range(20):
        if ts < 10:
            tk = _ticks(ts, gw_p95=35.0, gw_err=0.0)
            al = []
        elif 10 <= ts < 12:
            # Fault hits at t=10; loop acts at t=10
            tk = _ticks(ts, gw_p95=280.0, gw_err=0.25)
            al = [_alert(ts, entity="compute->storage", signal="rtt_ms")]
        else:
            # Action (enable_cache_fallback) resolves SLO by t=12!
            tk = _ticks(ts, gw_p95=40.0, gw_err=0.01)
            al = []
        all_ticks.extend(tk)
        loop.step(ts, tk, al)

    assert transport.gateway_policy["read_cache_fallback"] is True
    assert any(r.state == "verified_ok" for r in loop.audit_log)
    assert loop.state in {LoopState.COOLDOWN, LoopState.IDLE}

    ev = GroundTruthEvent(
        event_id="ev1",
        experiment_id="exp-rec",
        fault_class=FaultClass.NET_PARTITION,
        target_type=TargetType.LINK,
        target_id="compute->storage",
        params={},
        t_inject_ns=t0 + 10 * 1_000_000_000,
        t_clear_ns=t0 + 18 * 1_000_000_000,
        cleaned_up=True,
    )
    report = compute_stage2_metrics(
        experiment_id="exp-rec",
        t_origin_ns=t0,
        duration_sec=20,
        events=[ev],
        ticks=all_ticks,
        audit_records=loop.audit_log,
    )
    assert report.recovery_success_rate == 1.0
    assert report.mttr_sec == 2.0
    assert report.oscillation_violations == 0
    assert report.collateral_damage_area == 0.0
