"""Uncertainty-aware counterfactual digital twin for risk-bounded remediation gating."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import numpy as np

from control_plane.topology import DependencyGraph
from schemas.models import (
    ActionType,
    CausalDiagnosis,
    MetricTick,
    RemediationAction,
    TwinPrediction,
)

DEFAULT_POOL_CAPS: dict[str, int] = {
    "gateway": 64,
    "auth": 48,
    "compute": 32,
    "storage": 32,
}


@dataclass(frozen=True)
class TwinConfig:
    read_ratio: float = 0.30
    slo_p95_ms: float = 120.0
    slo_error_rate: float = 0.05
    collateral_cap: float = 0.25
    min_utility_margin: float = 0.05
    uncertainty_penalty_weight: float = 0.35


@dataclass
class TwinState:
    """Calibrated service and link parameters learned from telemetry ticks."""

    base_service_ms: dict[str, float]
    base_rps: dict[str, float]
    inc_service_ms: dict[str, float]
    inc_error_rate: dict[str, float]
    inc_rps: dict[str, float]
    link_rtt_ms: dict[str, float]
    link_drop_pct: dict[str, float]
    residual_cv: float  # Empirical coefficient of variation for prediction intervals


def calibrate_twin_state(
    baseline_ticks: list[MetricTick],
    incident_ticks: list[MetricTick],
) -> TwinState:
    """Fit analytical queuing/propagation parameters from healthy & current ticks."""
    services = sorted({t.entity_id for t in baseline_ticks + incident_ticks if t.entity_type == "service"})
    links = sorted({t.entity_id for t in baseline_ticks + incident_ticks if t.entity_type == "link"})

    base_idx: dict[str, list[MetricTick]] = {}
    for t in baseline_ticks:
        base_idx.setdefault(t.entity_id, []).append(t)
    inc_idx: dict[str, list[MetricTick]] = {}
    for t in incident_ticks:
        inc_idx.setdefault(t.entity_id, []).append(t)

    def _mean(idx: dict[str, list[MetricTick]], eid: str, attr: str, default: float) -> float:
        vals = [getattr(t, attr) for t in idx.get(eid, ()) if getattr(t, attr) is not None]
        return float(np.mean(vals)) if vals else default

    base_ms = {s: max(1.0, _mean(base_idx, s, "p95_ms", 15.0)) for s in services}
    base_rps = {s: _mean(base_idx, s, "rps", 10.0) for s in services}
    inc_ms = {s: max(1.0, _mean(inc_idx, s, "p95_ms", base_ms[s])) for s in services}
    inc_err = {s: _mean(inc_idx, s, "error_rate", 0.0) for s in services}
    inc_rps = {s: _mean(inc_idx, s, "rps", base_rps[s]) for s in services}

    link_rtt = {e: max(0.2, _mean(inc_idx, e, "rtt_ms", 1.0)) for e in links}
    link_drop = {e: max(0.0, _mean(inc_idx, e, "packet_drop_pct", 0.0)) for e in links}

    gw_vals = [t.p95_ms for t in baseline_ticks if t.entity_id == "gateway" and t.p95_ms > 0]
    cv = float(np.std(gw_vals) / max(1.0, float(np.mean(gw_vals)))) if len(gw_vals) >= 3 else 0.25
    cv = min(0.6, max(0.12, cv))

    return TwinState(
        base_service_ms=base_ms,
        base_rps=base_rps,
        inc_service_ms=inc_ms,
        inc_error_rate=inc_err,
        inc_rps=inc_rps,
        link_rtt_ms=link_rtt,
        link_drop_pct=link_drop,
        residual_cv=cv,
    )


class CounterfactualDigitalTwin:
    """Topology-aware queuing & failure-propagation simulator for action gating."""

    def __init__(self, config: TwinConfig | None = None) -> None:
        self.cfg = config or TwinConfig()

    def _queuing_factor(self, rps: float, service_ms: float, pool_cap: int) -> float:
        """Compute nonlinear M/M/c-like queuing inflation factor."""
        cap_rps = (pool_cap * 1000.0) / max(1.0, service_ms)
        rho = min(0.98, max(0.0, rps / max(1.0, cap_rps)))
        return 1.0 / max(0.08, 1.0 - rho * 0.85)

    def simulate_action(
        self,
        graph: DependencyGraph,
        state: TwinState,
        diagnosis: CausalDiagnosis,
        action: RemediationAction,
        current_retries: int = 1,
    ) -> TwinPrediction:
        """Counterfactually predict post-action gateway p95, error_rate, collateral, and risk."""
        cur_gw_p95 = state.inc_service_ms.get("gateway", 50.0)
        cur_gw_err = state.inc_error_rate.get("gateway", 0.0)
        cur_rps = max(1.0, state.inc_rps.get("gateway", state.base_rps.get("gateway", 15.0)))

        # Baseline predicted outcome = status quo
        pred_p95 = cur_gw_p95
        pred_err = cur_gw_err
        collateral = 0.0
        epistemic = max(0.05, 1.0 - diagnosis.confidence)
        if diagnosis.abstain:
            epistemic = min(1.0, epistemic + 0.3)

        cause = diagnosis.top_cause
        domain = diagnosis.fault_domain

        if action.action_type == ActionType.ABSTAIN:
            pass

        elif action.action_type == ActionType.SHED_LOAD:
            max_rps = float(action.params.get("max_rps", 12.0))
            shed_frac = max(0.0, 1.0 - (max_rps / cur_rps))
            # Load shedding helps when a service is CPU/pool saturated, relieving queuing delay.
            if domain == "service_compute" and cause in state.inc_service_ms:
                svc_ms = state.inc_service_ms[cause]
                q_before = self._queuing_factor(cur_rps, svc_ms, DEFAULT_POOL_CAPS.get(cause, 32))
                q_after = self._queuing_factor(min(cur_rps, max_rps), state.base_service_ms.get(cause, 15.0) * 2.5, DEFAULT_POOL_CAPS.get(cause, 32))
                ratio = min(1.0, q_after / max(0.5, q_before))
                pred_p95 = max(state.base_service_ms.get("gateway", 35.0), cur_gw_p95 * ratio * 0.45)
                pred_err = max(shed_frac * 0.5, cur_gw_err * 0.25 + shed_frac * 0.35)
                collateral = shed_frac * 0.15  # 429 load-shed rejection trade-off
            else:
                # Shedding load does NOT fix a link partition or frozen storage node.
                pred_p95 = cur_gw_p95 * 0.92
                pred_err = min(1.0, cur_gw_err + shed_frac * 0.25)
                collateral = shed_frac * 0.35

        elif action.action_type == ActionType.ENABLE_CACHE_FALLBACK:
            cause_svc = cause.split("->", 1)[1] if "->" in cause else cause
            is_leaf_data = (
                "storage" in cause
                or "db" in cause
                or "cache" in cause
                or cause == "compute"
                or (
                    domain in {"link_network", "service_hang"}
                    and "auth" not in cause_svc
                    and "gateway" not in cause_svc
                )
            )
            if is_leaf_data:
                # Stale read cache rescues read_ratio fraction of failing/slow requests.
                rr = self.cfg.read_ratio
                pred_p95 = (1.0 - rr) * cur_gw_p95 + rr * state.base_service_ms.get("gateway", 35.0)
                pred_err = (1.0 - rr) * cur_gw_err
                collateral = 0.02  # Minor stale-read trade-off, zero healthy-service harm
            else:
                # Auth failure runs before compute cache is reached -> zero help!
                pred_p95 = cur_gw_p95
                pred_err = cur_gw_err
                epistemic = min(1.0, epistemic + 0.2)

        elif action.action_type == ActionType.TUNE_TIMEOUTS:
            timeout_ms = float(action.params.get("timeout_ms", 400.0))
            new_retries = int(action.params.get("retries", 0))
            retry_factor = (1.0 + new_retries) / max(1.0, float(1 + current_retries))
            if domain == "link_network" or "compute" in cause or "storage" in cause or "db" in cause:
                pred_p95 = min(cur_gw_p95, timeout_ms * (1.0 + new_retries) + 30.0)
                # Cutting retries prevents retry-storm overload, whereas pure packet loss still drops
                # calls unless fallback caching absorbs failed reads.
                pred_err = cur_gw_err * (0.92 if cur_gw_err > 0.1 else 1.0) * (0.65 + 0.35 * retry_factor)
                if cur_gw_err <= 0.1 and timeout_ms < 250:
                    pred_err += 0.05
                pred_err = min(1.0, max(0.0, pred_err))
            else:
                pred_p95 = min(cur_gw_p95, timeout_ms * (1.0 + new_retries))
                pred_err = min(1.0, cur_gw_err + (0.15 if timeout_ms < 200 else 0.0))

        elif action.action_type == ActionType.RESTORE_CPU_QUOTA:
            if domain == "service_compute" and action.target == cause:
                pred_p95 = state.base_service_ms.get("gateway", 40.0) * 1.2
                pred_err = 0.01
                collateral = 0.0
            else:
                # Restoring CPU on a non-throttled service does nothing
                pred_p95 = cur_gw_p95
                pred_err = cur_gw_err
                epistemic = min(1.0, epistemic + 0.15)

        elif action.action_type == ActionType.RESTART_SERVICE:
            target = action.target
            blast = len(graph.ancestors(target)) + 1
            if domain == "service_hang" and target == cause:
                # Restarting an already-hung service recovers SLO after a brief transient;
                # because it is serving zero active traffic, marginal disruption is lower
                # than restarting healthy capacity (stays within Stage 5 hardened cap).
                pred_p95 = state.base_service_ms.get("gateway", 40.0) * 1.4
                pred_err = 0.08
                collateral = min(0.14, 0.04 * blast)
            else:
                # Restarting a healthy service or gateway during a link fault causes outage!
                pred_p95 = cur_gw_p95 * 1.15
                pred_err = min(1.0, cur_gw_err + 0.35)
                collateral = min(0.95, 0.25 * blast)

        elif action.action_type == ActionType.OPEN_CIRCUIT_BREAKER:
            pred_p95 = state.base_service_ms.get("gateway", 35.0)
            pred_err = 1.0 - (self.cfg.read_ratio if action.params.get("read_cache_fallback") else 0.0)
            collateral = 0.45

        spread = max(10.0, pred_p95 * (state.residual_cv + 0.5 * epistemic))
        p95_low = max(1.0, pred_p95 - spread)
        p95_high = pred_p95 + spread

        # Normalized utility: positive when error & latency improve enough to outweigh collateral & uncertainty.
        err_gain = (cur_gw_err - pred_err) * 2.5
        lat_gain = ((cur_gw_p95 - pred_p95) / max(50.0, cur_gw_p95)) * 0.8
        utility = err_gain + lat_gain - collateral - self.cfg.uncertainty_penalty_weight * epistemic

        rejection_reasons: list[str] = []
        if action.action_type != ActionType.ABSTAIN:
            if diagnosis.abstain:
                rejection_reasons.append("diagnosis_abstained")
            if collateral > self.cfg.collateral_cap:
                rejection_reasons.append(f"collateral_exceeds_cap({collateral:.2f}>{self.cfg.collateral_cap})")
            if p95_high > cur_gw_p95 * 1.25 and pred_err >= cur_gw_err:
                rejection_reasons.append("worst_case_latency_degrades")
            if utility < self.cfg.min_utility_margin:
                rejection_reasons.append(f"low_net_utility({utility:.3f}<{self.cfg.min_utility_margin})")

        return TwinPrediction(
            action_type=action.action_type,
            target=action.target,
            params=action.params,
            predicted_p95_ms=round(pred_p95, 2),
            predicted_p95_low_ms=round(p95_low, 2),
            predicted_p95_high_ms=round(p95_high, 2),
            predicted_error_rate=round(min(1.0, max(0.0, pred_err)), 4),
            predicted_collateral=round(collateral, 4),
            uncertainty=round(min(1.0, max(0.0, epistemic)), 4),
            expected_utility=round(utility, 4),
            approved=(len(rejection_reasons) == 0),
            rejection_reason="; ".join(rejection_reasons),
        )

    def enumerate_candidates(self, diagnosis: CausalDiagnosis) -> list[RemediationAction]:
        """Generate discrete candidate interventions tailored to the diagnosed entity."""
        cause = diagnosis.top_cause
        src_svc = cause.split("->", 1)[0] if "->" in cause else ("compute" if cause == "storage" else cause)
        target_svc = cause.split("->", 1)[1] if "->" in cause else cause
        if not target_svc or target_svc == "unknown":
            target_svc = "gateway"
        if not src_svc or src_svc == "unknown":
            src_svc = "compute"

        candidates = [
            RemediationAction(
                action_id=f"cand-cache-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.ENABLE_CACHE_FALLBACK,
                target="gateway",
                params={"enabled": True},
                reason=f"twin_eval:{cause}",
                confidence=diagnosis.confidence,
            ),
            RemediationAction(
                action_id=f"cand-shed-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.SHED_LOAD,
                target="gateway",
                params={"max_rps": 10.0},
                reason=f"twin_eval:{cause}",
                confidence=diagnosis.confidence,
            ),
            RemediationAction(
                action_id=f"cand-timeout-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.TUNE_TIMEOUTS,
                target=src_svc,
                params={"timeout_ms": 350.0, "retries": 0},
                reason=f"twin_eval:{cause}",
                confidence=diagnosis.confidence,
            ),
            RemediationAction(
                action_id=f"cand-cpu-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.RESTORE_CPU_QUOTA,
                target=target_svc,
                params={"cpus": 0.75},
                reason=f"twin_eval:{cause}",
                confidence=diagnosis.confidence,
            ),
            RemediationAction(
                action_id=f"cand-restart-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.RESTART_SERVICE,
                target=target_svc,
                params={},
                reason=f"twin_eval:{cause}",
                confidence=diagnosis.confidence,
            ),
        ]
        return candidates

    def select_action(
        self,
        graph: DependencyGraph,
        baseline_ticks: list[MetricTick],
        incident_ticks: list[MetricTick],
        diagnosis: CausalDiagnosis,
        banned_actions: set[tuple[ActionType, str]] | None = None,
    ) -> tuple[RemediationAction, list[TwinPrediction]]:
        """Evaluate all candidates in the twin and pick the highest-utility safe action or ABSTAIN."""
        if diagnosis.abstain:
            return (
                RemediationAction(
                    action_id=f"abstain-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.ABSTAIN,
                    target="none",
                    params={},
                    reason=f"rca_abstained:{diagnosis.abstain_reason}",
                    confidence=diagnosis.confidence,
                ),
                [],
            )

        state = calibrate_twin_state(baseline_ticks, incident_ticks)
        candidates = self.enumerate_candidates(diagnosis)
        if banned_actions:
            candidates = [c for c in candidates if (c.action_type, c.target) not in banned_actions]
        if not candidates:
            return (
                RemediationAction(
                    action_id=f"abstain-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.ABSTAIN,
                    target="none",
                    params={},
                    reason="all_candidates_banned_after_rollback",
                    confidence=diagnosis.confidence,
                ),
                [],
            )
        predictions = [self.simulate_action(graph, state, diagnosis, c) for c in candidates]

        approved_pairs = [
            (cand, pred)
            for cand, pred in zip(candidates, predictions, strict=True)
            if pred.approved
        ]
        if not approved_pairs:
            best_rej = max(predictions, key=lambda p: p.expected_utility)
            return (
                RemediationAction(
                    action_id=f"abstain-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.ABSTAIN,
                    target="none",
                    params={},
                    reason=f"twin_gate_rejected_all:{best_rej.rejection_reason}",
                    confidence=diagnosis.confidence,
                ),
                predictions,
            )

        best_cand, _ = max(approved_pairs, key=lambda pair: pair[1].expected_utility)
        return best_cand, predictions
