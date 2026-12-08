"""Topology-aware causal Root Cause Analysis (RCA) with uncertainty-calibrated abstention."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass

import numpy as np

from control_plane.topology import DependencyGraph
from schemas.models import AnomalyAlert, CausalCandidate, CausalDiagnosis, MetricTick


@dataclass(frozen=True)
class RCAConfig:
    temperature: float = 1.5
    min_confidence: float = 0.36
    min_margin: float = 0.10
    min_evidence_score: float = 1.2


def _index_by_entity(ticks: list[MetricTick]) -> dict[str, list[MetricTick]]:
    by_eid: dict[str, list[MetricTick]] = {}
    for t in ticks:
        by_eid.setdefault(t.entity_id, []).append(t)
    return by_eid


def _mean_attr(ticks_by_id: dict[str, list[MetricTick]], entity_id: str, attr: str, default: float = 0.0) -> float:
    vals = [
        getattr(t, attr)
        for t in ticks_by_id.get(entity_id, ())
        if getattr(t, attr) is not None
    ]
    return float(np.mean(vals)) if vals else default


def _softmax(scores: list[float], temperature: float) -> list[float]:
    if not scores:
        return []
    t = max(0.1, temperature)
    m = max(scores)
    exps = [math.exp((s - m) / t) for s in scores]
    tot = sum(exps) or 1.0
    return [e / tot for e in exps]


class CausalGraphRCA:
    """Structural causal fault localizer separating network links, services, and symptoms."""

    def __init__(self, experiment_id: str, config: RCAConfig | None = None) -> None:
        self.experiment_id = experiment_id
        self.cfg = config or RCAConfig()

    def diagnose(
        self,
        ts_sec: int,
        graph: DependencyGraph,
        baseline_ticks: list[MetricTick],
        incident_ticks: list[MetricTick],
        alerts: list[AnomalyAlert] | None = None,
    ) -> CausalDiagnosis:
        """Rank candidate root causes (services + links) and quantify abstention uncertainty."""
        services = sorted(graph.nodes | {t.entity_id for t in incident_ticks if t.entity_type == "service"})
        links = sorted(
            set(graph.edges.keys()) | {t.entity_id for t in incident_ticks if t.entity_type == "link"}
        )

        raw_scores: dict[str, float] = {}
        evidences: dict[str, str] = {}
        entity_types: dict[str, str] = {}

        base_idx = _index_by_entity(baseline_ticks)
        inc_idx = _index_by_entity(incident_ticks)

        # Precompute raw baseline vs incident deltas for every service and link.
        svc_p95_delta: dict[str, float] = {}
        svc_err_delta: dict[str, float] = {}
        link_rtt_delta: dict[str, float] = {}
        link_drop_delta: dict[str, float] = {}

        for s in services:
            b_p95 = _mean_attr(base_idx, s, "p95_ms", 15.0)
            i_p95 = _mean_attr(inc_idx, s, "p95_ms", b_p95)
            b_err = _mean_attr(base_idx, s, "error_rate", 0.0)
            i_err = _mean_attr(inc_idx, s, "error_rate", 0.0)
            svc_p95_delta[s] = max(0.0, i_p95 - b_p95)
            svc_err_delta[s] = max(0.0, i_err - b_err)

        for e in links:
            b_rtt = _mean_attr(base_idx, e, "rtt_ms", 2.0)
            i_rtt = _mean_attr(inc_idx, e, "rtt_ms", b_rtt)
            b_drop = _mean_attr(base_idx, e, "packet_drop_pct", 0.0)
            i_drop = _mean_attr(inc_idx, e, "packet_drop_pct", 0.0)
            link_rtt_delta[e] = max(0.0, i_rtt - b_rtt)
            link_drop_delta[e] = max(0.0, i_drop - b_drop)

        # 1. Score network links directly from L4 RTT/drop telemetry + caller latency vs callee stability.
        link_local: dict[str, float] = {}
        for e in links:
            src, dst = e.split("->", 1) if "->" in e else ("", "")
            b_rtt = max(5.0, _mean_attr(base_idx, e, "rtt_ms", 2.0))
            rtt_z = link_rtt_delta[e] / b_rtt
            drop_z = link_drop_delta[e] / 12.5  # 25% drop -> +2.0, 100% drop -> +8.0

            # If src slows/errors without dst's own latency rising proportionally, blame link e.
            dst_p95_d = svc_p95_delta.get(dst, 0.0)
            edge_span_d = max(0.0, _mean_attr(inc_idx, e, "p95_ms", 0.0) - _mean_attr(base_idx, e, "p95_ms", 0.0))
            # Note: under net_delay, server span at dst stays small while rtt_z jumps;
            # under net_loss/bw_cap, link_rtt_delta or caller error rises.
            loss_symptom = 1.5 if (drop_z >= 0.8 or rtt_z >= 2.0) else 0.0
            unexplained_edge = max(0.0, (edge_span_d - dst_p95_d) / 25.0)
            score = min(10.0, 0.8 * rtt_z + 1.1 * drop_z + loss_symptom + 0.4 * unexplained_edge)
            link_local[e] = score
            entity_types[e] = "link"
            evidences[e] = f"rtt+{link_rtt_delta[e]:.1f}ms,drop+{link_drop_delta[e]:.1f}%"

        # 2. Score services using intrinsic latency/errors (subtracting downstream causal propagation).
        svc_local: dict[str, float] = {}
        svc_collapsed: dict[str, bool] = {}
        for s in services:
            b_p95 = max(12.0, _mean_attr(base_idx, s, "p95_ms", 15.0))
            b_rps = _mean_attr(base_idx, s, "rps", 0.0)
            i_rps = _mean_attr(inc_idx, s, "rps", 0.0)
            children = graph.children.get(s, [])

            downstream_lat = 0.0
            downstream_err = 0.0
            for c in children:
                w = graph.edge_weight(s, c) or 1.0
                edge_id = f"{s}->{c}"
                downstream_lat += w * (svc_p95_delta.get(c, 0.0) + 1.8 * link_rtt_delta.get(edge_id, 0.0))
                downstream_err = max(
                    downstream_err,
                    svc_err_delta.get(c, 0.0) + (link_drop_delta.get(edge_id, 0.0) / 100.0),
                )

            intrinsic_lat_d = max(0.0, svc_p95_delta[s] - downstream_lat)
            intrinsic_err_d = max(0.0, svc_err_delta[s] - downstream_err)
            lat_z = intrinsic_lat_d / b_p95
            err_z = intrinsic_err_d * 10.0

            # Detect frozen/paused service: parents send traffic & fail, incoming link is healthy
            # (kernel TCP SYN-ACK still responds on pause, unlike net_partition/bw_cap), yet s sees rps collapse.
            parents = graph.parents.get(s, [])
            parent_active = any(_mean_attr(inc_idx, p, "rps", 0.0) > 1.0 for p in parents)
            parent_err = max((svc_err_delta.get(p, 0.0) for p in parents), default=0.0)
            incoming_link_broken = any(
                link_drop_delta.get(f"{p}->{s}", 0.0) >= 25.0 or link_rtt_delta.get(f"{p}->{s}", 0.0) >= 80.0
                for p in parents
            )
            collapse_bonus = 0.0
            i_svc_p95 = _mean_attr(inc_idx, s, "p95_ms", 0.0)
            if (
                parent_active
                and b_rps >= 2.0
                and i_rps <= 0.05
                and i_svc_p95 <= 5.0
                and parent_err >= 0.1
                and not incoming_link_broken
            ):
                collapse_bonus = 6.0
                svc_collapsed[s] = True
            else:
                svc_collapsed[s] = False

            # Starvation check: if all parents dropped in RPS (e.g. auth failed upstream), do not blame s.
            parents_starved = bool(parents) and all(
                _mean_attr(inc_idx, p, "rps", 0.0) <= 0.25 * max(1.0, _mean_attr(base_idx, p, "rps", 1.0))
                for p in parents
            )
            if parents_starved and collapse_bonus == 0.0:
                lat_z *= 0.2

            score = min(10.0, lat_z + err_z + collapse_bonus)
            svc_local[s] = score
            entity_types[s] = "service"
            evidences[s] = f"intrinsic_p95+{intrinsic_lat_d:.1f}ms,err+{intrinsic_err_d:.2f},collapse={collapse_bonus:.1f}"

        # Second pass: propagate collapsed-descendant & incoming-link discounts cleanly up the DAG.
        for s in services:
            desc = graph.descendants(s)
            if any(svc_collapsed.get(d, False) for d in desc):
                svc_local[s] *= 0.15
            incoming_link_max = max(
                (link_local.get(f"{p}->{s}", 0.0) for p in graph.parents.get(s, [])),
                default=0.0,
            )
            if incoming_link_max >= 3.0 and not svc_collapsed.get(s, False):
                svc_local[s] = max(0.0, svc_local[s] - 0.5 * incoming_link_max)

        # 3. Combine local evidence with causal ancestor propagation & downstream-blame suppression.
        for s in services:
            anc = graph.ancestors(s)
            anc_symptom = (
                sum(1 for a in anc if svc_p95_delta.get(a, 0.0) > 25.0 or svc_err_delta.get(a, 0.0) > 0.05)
                / max(1, len(anc))
                if anc
                else 0.0
            )
            child_max = max(
                [svc_local.get(c, 0.0) for c in graph.children.get(s, [])]
                + [link_local.get(f"{s}->{c}", 0.0) for c in graph.children.get(s, [])],
                default=0.0,
            )
            raw_scores[s] = max(0.0, svc_local[s] + 1.2 * anc_symptom - 0.65 * child_max)

        for e in links:
            src, _dst = e.split("->", 1) if "->" in e else ("", "")
            anc = ({src} | graph.ancestors(src)) if src else set()
            anc_symptom = (
                sum(1 for a in anc if svc_p95_delta.get(a, 0.0) > 25.0 or svc_err_delta.get(a, 0.0) > 0.05)
                / max(1, len(anc))
                if anc
                else 0.0
            )
            raw_scores[e] = max(0.0, link_local[e] + 1.2 * anc_symptom)

        ordered_ids = sorted(raw_scores.keys(), key=lambda k: raw_scores[k], reverse=True)
        max_raw_val = raw_scores[ordered_ids[0]] if ordered_ids else 0.0
        # Keep suspects above a proportional noise floor so suppressed fan-in symptoms in large
        # (20-50+ service) topologies do not dilute posterior confidence of a clear root cause.
        cutoff = max(0.35, 0.25 * max_raw_val)
        active_ids = [k for k in ordered_ids if raw_scores[k] >= cutoff][:12]
        if len(active_ids) < min(3, len(ordered_ids)):
            active_ids = ordered_ids[: min(3, len(ordered_ids))]
        active_probs = _softmax([raw_scores[k] for k in active_ids], self.cfg.temperature)
        prob_map = dict(zip(active_ids, active_probs, strict=True))
        candidates = [
            CausalCandidate(
                entity_id=eid,
                entity_type=entity_types[eid],  # type: ignore[arg-type]
                probability=round(prob_map.get(eid, 0.0), 4),
                raw_score=round(raw_scores[eid], 3),
                evidence=evidences[eid],
            )
            for eid in ordered_ids
        ]

        if not candidates:
            return CausalDiagnosis(
                diagnosis_id=f"diag-{ts_sec}-{uuid.uuid4().hex[:6]}",
                experiment_id=self.experiment_id,
                ts_sec=ts_sec,
                top_cause="unknown",
                fault_domain="unknown",
                confidence=0.0,
                margin=0.0,
                entropy_norm=1.0,
                abstain=True,
                abstain_reason="no_candidate_entities",
                candidates=[],
            )

        p1 = candidates[0].probability
        p2 = candidates[1].probability if len(candidates) > 1 else 0.0
        margin = max(0.0, p1 - p2)
        n = max(1, len(active_ids))
        entropy = -sum(p * math.log(max(1e-12, p)) for p in active_probs if p > 0.0)
        entropy_norm = (entropy / math.log(n)) if n > 1 else 0.0
        max_raw = candidates[0].raw_score

        abstain_reasons: list[str] = []
        if max_raw < self.cfg.min_evidence_score:
            abstain_reasons.append(f"weak_evidence({max_raw:.2f}<{self.cfg.min_evidence_score})")
        if p1 < self.cfg.min_confidence:
            abstain_reasons.append(f"low_confidence({p1:.2f}<{self.cfg.min_confidence})")
        if margin < self.cfg.min_margin:
            abstain_reasons.append(f"ambiguous_margin({margin:.2f}<{self.cfg.min_margin})")

        top = candidates[0]
        if abstain_reasons:
            domain = "unknown"
        elif top.entity_type == "link":
            domain = "link_network"
        elif "collapse=" in top.evidence and not top.evidence.endswith("collapse=0.0"):
            domain = "service_hang"
        else:
            domain = "service_compute"

        return CausalDiagnosis(
            diagnosis_id=f"diag-{ts_sec}-{uuid.uuid4().hex[:6]}",
            experiment_id=self.experiment_id,
            ts_sec=ts_sec,
            top_cause=top.entity_id,
            fault_domain=domain,  # type: ignore[arg-type]
            confidence=round(p1, 4),
            margin=round(margin, 4),
            entropy_norm=round(min(1.0, max(0.0, entropy_norm)), 4),
            abstain=bool(abstain_reasons),
            abstain_reason="; ".join(abstain_reasons),
            candidates=candidates,
        )


def naive_max_anomaly_rca(alerts: list[AnomalyAlert]) -> str:
    """Baseline RCA #1: blames whichever entity has the highest Stage 1 anomaly z-score."""
    if not alerts:
        return "unknown"
    best = max(alerts, key=lambda a: a.score)
    return best.entity_id


def naive_max_error_rca(incident_ticks: list[MetricTick]) -> str:
    """Baseline RCA #2: blames whichever service has the highest raw error_rate."""
    svc_ticks = [t for t in incident_ticks if t.entity_type == "service"]
    if not svc_ticks:
        return "unknown"
    by_svc: dict[str, list[float]] = {}
    for t in svc_ticks:
        by_svc.setdefault(t.entity_id, []).append(t.error_rate)
    return max(by_svc.keys(), key=lambda k: sum(by_svc[k]) / len(by_svc[k]))
