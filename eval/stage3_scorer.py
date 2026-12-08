"""Stage 3 evaluation metrics: AC@1, AC@3, MRR, Topology F1, and Abstention Calibration."""

from __future__ import annotations

from dataclasses import dataclass

from control_plane.topology import DependencyGraph
from schemas.models import CausalDiagnosis


@dataclass(frozen=True)
class RCATrial:
    ground_truth_target: str
    is_unseen_or_ambiguous: bool
    diagnosis: CausalDiagnosis
    naive_anomaly_top1: str
    naive_error_top1: str


@dataclass(frozen=True)
class Stage3EvalReport:
    total_trials: int
    seen_trials: int
    unseen_trials: int
    causal_ac_at_1: float
    causal_ac_at_3: float
    causal_mrr: float
    non_abstained_ac_at_1: float
    unseen_abstention_rate: float
    naive_anomaly_ac_at_1: float
    naive_error_ac_at_1: float


def compute_topology_f1(discovered: DependencyGraph, expected_edges: set[str]) -> float:
    """Compute edge discovery precision/recall F1 score."""
    got = set(discovered.edges.keys())
    if not got and not expected_edges:
        return 1.0
    if not got or not expected_edges:
        return 0.0
    tp = len(got & expected_edges)
    prec = tp / len(got)
    rec = tp / len(expected_edges)
    return round(2 * prec * rec / (prec + rec), 4) if (prec + rec) > 0 else 0.0


def evaluate_stage3_trials(trials: list[RCATrial]) -> Stage3EvalReport:
    """Compare CausalGraphRCA against naive baselines and measure abstention calibration."""
    seen = [t for t in trials if not t.is_unseen_or_ambiguous]
    unseen = [t for t in trials if t.is_unseen_or_ambiguous]

    def _rank(diag: CausalDiagnosis, gt: str) -> int | None:
        for idx, c in enumerate(diag.candidates, 1):
            if c.entity_id == gt:
                return idx
        return None

    ac1 = sum(1 for t in seen if _rank(t.diagnosis, t.ground_truth_target) == 1)
    ac3 = sum(1 for t in seen if (r := _rank(t.diagnosis, t.ground_truth_target)) is not None and r <= 3)
    mrr = sum(
        (1.0 / r) if (r := _rank(t.diagnosis, t.ground_truth_target)) is not None else 0.0
        for t in seen
    )

    non_abstained = [t for t in seen if not t.diagnosis.abstain]
    non_abstained_ac1 = (
        sum(1 for t in non_abstained if t.diagnosis.top_cause == t.ground_truth_target) / len(non_abstained)
        if non_abstained
        else 0.0
    )
    unseen_abstain = (
        sum(1 for t in unseen if t.diagnosis.abstain) / len(unseen)
        if unseen
        else 0.0
    )
    naive_anom_ac1 = sum(1 for t in seen if t.naive_anomaly_top1 == t.ground_truth_target)
    naive_err_ac1 = sum(1 for t in seen if t.naive_error_top1 == t.ground_truth_target)

    n_seen = max(1, len(seen))
    return Stage3EvalReport(
        total_trials=len(trials),
        seen_trials=len(seen),
        unseen_trials=len(unseen),
        causal_ac_at_1=round(ac1 / n_seen, 4),
        causal_ac_at_3=round(ac3 / n_seen, 4),
        causal_mrr=round(mrr / n_seen, 4),
        non_abstained_ac_at_1=round(non_abstained_ac1, 4),
        unseen_abstention_rate=round(unseen_abstain, 4),
        naive_anomaly_ac_at_1=round(naive_anom_ac1 / n_seen, 4),
        naive_error_ac_at_1=round(naive_err_ac1 / n_seen, 4),
    )
