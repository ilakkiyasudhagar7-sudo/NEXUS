"""Independent raw-window recovery and collateral-damage verifier (Stage 2)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from schemas.models import MetricTick


@dataclass(frozen=True)
class VerifierConfig:
    """Thresholds for verifying post-remediation recovery on raw MetricTicks."""

    slo_p95_ms: float = 120.0
    slo_error_rate: float = 0.05
    p95_improve_ratio: float = 0.85  # Must drop >= 15% if still above slo_p95_ms
    error_worsen_tolerance: float = 0.03
    collateral_p95_ratio: float = 1.5
    collateral_p95_abs_ms: float = 100.0
    collateral_error_delta: float = 0.05


@dataclass(frozen=True)
class VerificationResult:
    recovered: bool
    should_rollback: bool
    pre_error_rate: float
    pre_p95_ms: float
    post_error_rate: float
    post_p95_ms: float
    collateral_degradation: float
    reason: str


def _window_stats(ticks: list[MetricTick], entity_id: str) -> tuple[float, float]:
    rows = [t for t in ticks if t.entity_id == entity_id and t.rps > 0]
    if not rows:
        # Fallback if traffic dropped completely (e.g., total outage)
        all_rows = [t for t in ticks if t.entity_id == entity_id]
        if not all_rows:
            return 0.0, 0.0
        return float(np.mean([t.error_rate for t in all_rows])), float(np.mean([t.p95_ms for t in all_rows]))
    return float(np.mean([t.error_rate for t in rows])), float(np.mean([t.p95_ms for t in rows]))


def verify_remediation(
    pre_ticks: list[MetricTick],
    post_ticks: list[MetricTick],
    target_service: str = "gateway",
    cfg: VerifierConfig | None = None,
) -> VerificationResult:
    """Compare raw pre-action and post-settle windows to judge recovery and collateral harm.

    Evaluates directly on raw ``MetricTick`` windows rather than EWMA detector state
    so residual EWMA heat from pre-action timeouts never triggers false rollbacks.
    """
    vcfg = cfg or VerifierConfig()
    pre_err, pre_p95 = _window_stats(pre_ticks, "gateway")
    post_err, post_p95 = _window_stats(post_ticks, "gateway")

    # Compute collateral degradation across healthy non-target services.
    collateral = 0.0
    collateral_reasons: list[str] = []
    for svc in ("auth", "compute", "storage"):
        if svc == target_service:
            continue
        b_err, b_p95 = _window_stats(pre_ticks, svc)
        a_err, a_p95 = _window_stats(post_ticks, svc)
        err_delta = max(0.0, a_err - b_err)
        p95_excess = max(0.0, a_p95 - max(b_p95 * vcfg.collateral_p95_ratio, vcfg.collateral_p95_abs_ms))
        if err_delta > vcfg.collateral_error_delta or p95_excess > 0.0:
            collateral += err_delta + (p95_excess / 1000.0)
            collateral_reasons.append(f"{svc}(err+{err_delta:.2f},p95={a_p95:.1f}ms)")

    if collateral_reasons:
        return VerificationResult(
            recovered=False,
            should_rollback=True,
            pre_error_rate=round(pre_err, 4),
            pre_p95_ms=round(pre_p95, 2),
            post_error_rate=round(post_err, 4),
            post_p95_ms=round(post_p95, 2),
            collateral_degradation=round(collateral, 4),
            reason=f"collateral_damage:{','.join(collateral_reasons)}",
        )

    # Check if gateway worsened
    if post_err > pre_err + vcfg.error_worsen_tolerance:
        return VerificationResult(
            recovered=False,
            should_rollback=True,
            pre_error_rate=round(pre_err, 4),
            pre_p95_ms=round(pre_p95, 2),
            post_error_rate=round(post_err, 4),
            post_p95_ms=round(post_p95, 2),
            collateral_degradation=0.0,
            reason=f"error_rate_worsened:{pre_err:.3f}->{post_err:.3f}",
        )

    slo_healthy = post_err <= vcfg.slo_error_rate and post_p95 <= vcfg.slo_p95_ms
    meaningful_improve = (
        (pre_err > vcfg.slo_error_rate and post_err <= pre_err * 0.6)
        or (pre_p95 > vcfg.slo_p95_ms and post_p95 <= pre_p95 * vcfg.p95_improve_ratio and post_err <= pre_err + 0.01)
    )

    if slo_healthy or meaningful_improve:
        return VerificationResult(
            recovered=True,
            should_rollback=False,
            pre_error_rate=round(pre_err, 4),
            pre_p95_ms=round(pre_p95, 2),
            post_error_rate=round(post_err, 4),
            post_p95_ms=round(post_p95, 2),
            collateral_degradation=0.0,
            reason="slo_recovered" if slo_healthy else "significant_improvement",
        )

    return VerificationResult(
        recovered=False,
        should_rollback=True,
        pre_error_rate=round(pre_err, 4),
        pre_p95_ms=round(pre_p95, 2),
        post_error_rate=round(post_err, 4),
        post_p95_ms=round(post_p95, 2),
        collateral_degradation=0.0,
        reason=f"no_recovery:err={post_err:.3f},p95={post_p95:.1f}ms",
    )
