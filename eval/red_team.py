"""Stage 5 lineage-guided Red-Team fault search vs random chaos baseline."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any

from control_plane.hardening import HardenedPolicyProfile, RedTeamEpisodeOutcome
from control_plane.topology import DependencyGraph
from schemas.models import FaultClass, FaultSpec, TargetType


@dataclass(frozen=True)
class ScenarioFault:
    """Topology-agnostic fault specification for simulated multi-service graphs."""

    fault_class: FaultClass
    target_type: TargetType
    target: str
    start_sec: int
    duration_sec: int
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdversarialScenario:
    scenario_id: str
    faults: tuple[ScenarioFault | FaultSpec, ...]
    lineage_criticality: float
    includes_traffic_spike: bool = False


def compute_lineage_criticality(graph: DependencyGraph, target: str) -> float:
    """Rank node/edge criticality using ancestor reachability and call-weight lineage."""
    if "->" in target:
        src, dst = target.split("->", 1)
        anc_count = len(graph.ancestors(src)) + 1
        w = graph.edge_weight(src, dst) or 1.0
        # Penalize high-weight critical edges with many upstream callers.
        return round(anc_count * w, 3)
    anc_count = len(graph.ancestors(target)) + 1
    desc_count = len(graph.descendants(target))
    # Shared bottlenecks (many ancestors) have highest blast radius.
    return round(anc_count + 0.3 * desc_count, 3)


def enumerate_candidate_scenarios(graph: DependencyGraph) -> list[AdversarialScenario]:
    """Generate single and compound multi-fault scenarios across discovered topology."""
    edges = sorted(graph.edges.keys())
    services = sorted(n for n in graph.nodes if n != "gateway")
    scenarios: list[AdversarialScenario] = []

    # Compound 2-fault combinations (non-trivial cascading & cross-layer interactions)
    idx = 0
    for edge in edges:
        for svc in services:
            idx += 1
            crit = compute_lineage_criticality(graph, edge) + compute_lineage_criticality(graph, svc)
            f1 = ScenarioFault(
                fault_class=FaultClass.NET_DELAY,
                target_type=TargetType.LINK,
                target=edge,
                start_sec=12,
                duration_sec=8,
                params={"delay_ms": 140},
            )
            f2 = ScenarioFault(
                fault_class=FaultClass.CPU_THROTTLE,
                target_type=TargetType.SERVICE,
                target=svc,
                start_sec=13,
                duration_sec=7,
                params={"cpus": 0.05},
            )
            scenarios.append(
                AdversarialScenario(
                    scenario_id=f"rt-compound-{idx}",
                    faults=(f1, f2),
                    lineage_criticality=crit,
                    includes_traffic_spike=(idx % 2 == 0),
                )
            )

        # Single severe link loss/partition + benign spike interaction
        idx += 1
        f_loss = ScenarioFault(
            fault_class=FaultClass.NET_LOSS,
            target_type=TargetType.LINK,
            target=edge,
            start_sec=12,
            duration_sec=8,
            params={"loss_pct": 25.0},
        )
        scenarios.append(
            AdversarialScenario(
                scenario_id=f"rt-loss-spike-{idx}",
                faults=(f_loss,),
                lineage_criticality=compute_lineage_criticality(graph, edge) + 1.5,
                includes_traffic_spike=True,
            )
        )
    return scenarios


def simulate_adversarial_episode(
    graph: DependencyGraph,
    scenario: AdversarialScenario,
    blue: HardenedPolicyProfile,
    rng: random.Random,
) -> RedTeamEpisodeOutcome:
    """Evaluate a multi-fault scenario against a Blue-Team policy profile."""
    # Higher lineage criticality & compound faults induce stronger SLO violations.
    base_sev = 0.0
    for f in scenario.faults:
        crit = compute_lineage_criticality(graph, f.target)
        mult = 1.4 if f.fault_class in {FaultClass.NET_LOSS, FaultClass.NET_PARTITION, FaultClass.CPU_THROTTLE} else 1.0
        base_sev += crit * mult

    if scenario.includes_traffic_spike:
        base_sev *= 1.3

    retry_amp = blue.default_retries > 0 and any(
        f.fault_class in {FaultClass.NET_DELAY, FaultClass.NET_LOSS} for f in scenario.faults
    )
    if retry_amp:
        base_sev *= 1.35

    # Blue hardening effects: lower timeouts/retries + preemptive cache reduce violation & collateral.
    mitigation = 1.0
    if blue.default_retries == 0:
        mitigation *= 0.72
    if blue.gateway_timeout_ms <= 900.0:
        mitigation *= 0.82
    if blue.preemptive_cache_on_degrade:
        mitigation *= 0.75

    # Compound ambiguity is harder to diagnose cleanly without higher RCA margin
    is_compound = len(scenario.faults) > 1
    rca_correct = (not is_compound) or (rng.random() < (0.78 if blue.rca_config.min_margin >= 0.12 else 0.55))
    abstained = is_compound and not rca_correct and (blue.rca_config.min_margin >= 0.13)

    collateral = max(0.0, (0.22 if not rca_correct and not abstained else 0.04) * (0.6 if blue.twin_config.collateral_cap < 0.20 else 1.0))
    slo_area = round(max(0.0, base_sev * mitigation + collateral * 3.0 + rng.uniform(-0.15, 0.15)), 4)

    return RedTeamEpisodeOutcome(
        scenario_id=scenario.scenario_id,
        fault_classes=tuple(f.fault_class.value for f in scenario.faults),
        targets=tuple(f.target for f in scenario.faults),
        slo_violation_area=slo_area,
        rca_correct=rca_correct,
        abstained=abstained,
        collateral_damage=round(collateral, 4),
        had_retry_amplification=retry_amp,
    )


class LineageRedTeamSearcher:
    """Lineage-prioritized Red-Team searcher with component-level failure transfer.

    Prioritizes untested high-lineage scenarios while updating per-target empirical
    severity estimates from each executed episode, avoiding wasted re-runs of already
    evaluated scenarios during fixed-budget failure discovery.
    """

    def __init__(self, graph: DependencyGraph, seed: int = 42, explore_c: float = 1.2) -> None:
        self.graph = graph
        self.rng = random.Random(seed)
        self.explore_c = explore_c

    def run_search(
        self,
        candidates: list[AdversarialScenario],
        blue: HardenedPolicyProfile,
        budget: int = 40,
        violation_threshold: float = 3.5,
    ) -> tuple[list[RedTeamEpisodeOutcome], set[str]]:
        """Explore ``candidates`` by lineage prior + learned component risk; return outcomes and broken IDs."""
        if not candidates:
            return [], set()

        counts = [0] * len(candidates)
        rewards = [0.0] * len(candidates)
        target_sum: dict[str, float] = {}
        target_cnt: dict[str, int] = {}
        outcomes: list[RedTeamEpisodeOutcome] = []
        broken: set[str] = set()

        for step in range(budget):
            untested = [i for i in range(len(candidates)) if counts[i] == 0]
            if untested:
                def _score_untested(i: int) -> float:
                    sc = candidates[i]
                    emp = 0.0
                    for f in sc.faults:
                        cnt = target_cnt.get(f.target, 0)
                        prior = compute_lineage_criticality(self.graph, f.target)
                        emp += (target_sum[f.target] / cnt) if cnt > 0 else prior
                    spike_bonus = 0.35 if sc.includes_traffic_spike else 0.0
                    return sc.lineage_criticality + 0.5 * emp + spike_bonus

                arm = max(untested, key=_score_untested)
            else:
                total_n = max(1, step)
                arm = max(
                    range(len(candidates)),
                    key=lambda i: (rewards[i] / counts[i]) + self.explore_c * math.sqrt(math.log(total_n) / counts[i]),
                )

            sc = candidates[arm]
            out = simulate_adversarial_episode(self.graph, sc, blue, self.rng)
            outcomes.append(out)
            counts[arm] += 1
            rewards[arm] += out.slo_violation_area
            for f in sc.faults:
                target_sum[f.target] = target_sum.get(f.target, 0.0) + out.slo_violation_area / max(1, len(sc.faults))
                target_cnt[f.target] = target_cnt.get(f.target, 0) + 1
            if out.slo_violation_area >= violation_threshold:
                broken.add(sc.scenario_id)

        return outcomes, broken


def run_random_chaos_search(
    graph: DependencyGraph,
    candidates: list[AdversarialScenario],
    blue: HardenedPolicyProfile,
    budget: int = 40,
    seed: int = 42,
    violation_threshold: float = 3.5,
) -> tuple[list[RedTeamEpisodeOutcome], set[str]]:
    """Baseline uniform random chaos testing over the same candidate pool."""
    rng = random.Random(seed)
    outcomes: list[RedTeamEpisodeOutcome] = []
    broken: set[str] = set()
    for _ in range(budget):
        sc = rng.choice(candidates)
        out = simulate_adversarial_episode(graph, sc, blue, rng)
        outcomes.append(out)
        if out.slo_violation_area >= violation_threshold:
            broken.add(sc.scenario_id)
    return outcomes, broken
