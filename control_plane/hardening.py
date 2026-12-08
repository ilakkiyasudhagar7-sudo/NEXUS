"""Stage 5 Blue-Team resilience hardening from Red-Team failure traces."""

from __future__ import annotations

from dataclasses import dataclass

from control_plane.digital_twin import TwinConfig
from control_plane.rca import RCAConfig


@dataclass(frozen=True)
class HardenedPolicyProfile:
    """Verifiable non-cheating resilience parameters learned by Blue Team."""

    default_retries: int
    gateway_timeout_ms: float
    compute_timeout_ms: float
    rca_config: RCAConfig
    twin_config: TwinConfig
    preemptive_cache_on_degrade: bool


def default_blue_profile() -> HardenedPolicyProfile:
    return HardenedPolicyProfile(
        default_retries=1,
        gateway_timeout_ms=1200.0,
        compute_timeout_ms=700.0,
        rca_config=RCAConfig(),
        twin_config=TwinConfig(),
        preemptive_cache_on_degrade=False,
    )


@dataclass(frozen=True)
class RedTeamEpisodeOutcome:
    scenario_id: str
    fault_classes: tuple[str, ...]
    targets: tuple[str, ...]
    slo_violation_area: float
    rca_correct: bool
    abstained: bool
    collateral_damage: float
    had_retry_amplification: bool


class BlueTeamHardener:
    """Updates Blue-Team budgets and risk-gating thresholds from training episodes."""

    def harden(
        self,
        base: HardenedPolicyProfile,
        training_outcomes: list[RedTeamEpisodeOutcome],
    ) -> HardenedPolicyProfile:
        if not training_outcomes:
            return base

        retry_amp_rate = sum(1 for o in training_outcomes if o.had_retry_amplification) / len(training_outcomes)
        misdiag_rate = sum(
            1 for o in training_outcomes if not o.abstained and not o.rca_correct
        ) / len(training_outcomes)
        high_collateral_rate = sum(
            1 for o in training_outcomes if o.collateral_damage > 0.10
        ) / len(training_outcomes)

        # Cut retry amplification & bound downstream timeouts when compound faults saturate pools.
        new_retries = 0 if retry_amp_rate >= 0.25 else base.default_retries
        new_gw_timeout = max(450.0, base.gateway_timeout_ms * (0.65 if retry_amp_rate >= 0.25 else 1.0))
        new_cp_timeout = max(350.0, base.compute_timeout_ms * (0.70 if retry_amp_rate >= 0.25 else 1.0))

        # Tighten RCA margin when compound faults cause misdiagnosis.
        new_margin = min(0.22, base.rca_config.min_margin + (0.04 if misdiag_rate > 0.15 else 0.0))
        new_conf = min(0.50, base.rca_config.min_confidence + (0.04 if misdiag_rate > 0.15 else 0.0))

        # Tighten Twin collateral cap & uncertainty weight when collateral harm occurs.
        new_col_cap = max(0.12, base.twin_config.collateral_cap - (0.08 if high_collateral_rate > 0.15 else 0.0))
        new_unc_w = min(0.60, base.twin_config.uncertainty_penalty_weight + (0.10 if high_collateral_rate > 0.15 else 0.0))

        return HardenedPolicyProfile(
            default_retries=new_retries,
            gateway_timeout_ms=round(new_gw_timeout, 1),
            compute_timeout_ms=round(new_cp_timeout, 1),
            rca_config=RCAConfig(
                temperature=base.rca_config.temperature,
                min_confidence=round(new_conf, 3),
                min_margin=round(new_margin, 3),
                min_evidence_score=base.rca_config.min_evidence_score,
            ),
            twin_config=TwinConfig(
                read_ratio=base.twin_config.read_ratio,
                slo_p95_ms=base.twin_config.slo_p95_ms,
                slo_error_rate=base.twin_config.slo_error_rate,
                collateral_cap=round(new_col_cap, 3),
                min_utility_margin=base.twin_config.min_utility_margin,
                uncertainty_penalty_weight=round(new_unc_w, 3),
            ),
            preemptive_cache_on_degrade=(retry_amp_rate >= 0.20 or high_collateral_rate >= 0.20),
        )
