"""Stage 4 sim-to-real calibration and twin-gating ablation evaluator."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from schemas.models import TwinPrediction


@dataclass(frozen=True)
class SimToRealSample:
    prediction: TwinPrediction
    pre_p95_ms: float
    actual_post_p95_ms: float
    pre_error_rate: float
    actual_post_error_rate: float


@dataclass(frozen=True)
class Stage4EvalReport:
    total_trials: int
    p95_mape: float
    error_rate_mae: float
    directional_agreement: float
    interval_coverage: float
    twin_rejected_harmful_count: int


def evaluate_twin_fidelity(samples: list[SimToRealSample]) -> Stage4EvalReport:
    """Validate digital-twin counterfactual predictions against real post-action outcomes."""
    if not samples:
        return Stage4EvalReport(0, 0.0, 0.0, 1.0, 1.0, 0)

    mapes: list[float] = []
    maes: list[float] = []
    dir_ok = 0
    covered = 0
    rejected_harmful = 0

    for s in samples:
        denom = max(10.0, s.actual_post_p95_ms)
        mapes.append(abs(s.prediction.predicted_p95_ms - s.actual_post_p95_ms) / denom)
        maes.append(abs(s.prediction.predicted_error_rate - s.actual_post_error_rate))

        pred_improved = (s.prediction.predicted_error_rate < s.pre_error_rate) or (
            s.prediction.predicted_p95_ms < s.pre_p95_ms
        )
        actual_improved = (s.actual_post_error_rate < s.pre_error_rate) or (
            s.actual_post_p95_ms < s.pre_p95_ms
        )
        if pred_improved == actual_improved:
            dir_ok += 1

        if s.prediction.predicted_p95_low_ms <= s.actual_post_p95_ms <= s.prediction.predicted_p95_high_ms:
            covered += 1

        if not s.prediction.approved and not actual_improved:
            rejected_harmful += 1

    n = len(samples)
    return Stage4EvalReport(
        total_trials=n,
        p95_mape=round(float(np.mean(mapes)), 4),
        error_rate_mae=round(float(np.mean(maes)), 4),
        directional_agreement=round(dir_ok / n, 4),
        interval_coverage=round(covered / n, 4),
        twin_rejected_harmful_count=rejected_harmful,
    )
