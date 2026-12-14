
"""Stage 6 multi-service (20-50 services) scale benchmark, baseline comparison, and ablation runner."""

from __future__ import annotations

import json
import math
import random
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psutil

from control_plane.actuator import Actuator
from control_plane.hardening import BlueTeamHardener, HardenedPolicyProfile, default_blue_profile
from control_plane.nexus_controller import ControllerMode, NexusClosedLoopController
from control_plane.remediation_loop import LoopConfig
from control_plane.topology import DependencyGraph, discover_dependency_graph
from schemas.commands import CommandResult
from schemas.models import ActionType, MetricTick, SpanRecord


@dataclass(frozen=True)
class ScaleScenario:
    scenario_id: str
    category: str
    root_causes: tuple[str, ...]
    fault_start_sec: int = 10
    fault_end_sec: int = 28
    duration_sec: int = 34
    expected_abstain: bool = False


@dataclass(frozen=True)
class ModeBenchmarkSummary:
    num_services: int
    mode: str
    num_scenarios: int
    rca_ac_at_1: float
    rca_ac_at_3: float
    recovery_success_rate: float
    mean_mttr_sec: float | None
    collateral_harm_rate: float
    unnecessary_intervention_rate: float
    abstain_precision: float
    mean_cycle_ms: float
    max_cycle_ms: float
    p95_cycle_ms: float


def build_scale_topology(num_services: int, seed: int = 42) -> tuple[DependencyGraph, list[SpanRecord]]:
    """Build a realistic multi-tier DAG with fan-in, fan-out, and shared leaf DBs."""
    rng = random.Random(seed)
    t0 = 1_700_000_000_000_000_000

    n_t1 = max(2, num_services // 6)
    n_t3 = max(2, num_services // 5)
    n_t2 = max(2, num_services - 1 - n_t1 - n_t3)

    t1 = ["auth"] + [f"router_{i}" for i in range(1, n_t1)]
    t2 = [f"compute_{i}" for i in range(n_t2)]
    t3 = [f"storage_db_{i}" for i in range(n_t3)]

    edges: list[tuple[str, str]] = []

    for node in t1:
        edges.append(("gateway", node))

    for i, node2 in enumerate(t2):
        r_primary = t1[1 + (i % max(1, len(t1) - 1))] if len(t1) > 1 else t1[0]
        edges.append((r_primary, node2))

        if i % 3 == 0:
            edges.append(("gateway", node2))

    for i, node2 in enumerate(t2):
        edges.append((node2, t3[i % len(t3)]))

        if len(t3) > 1 and i % 2 == 0:
            edges.append((node2, t3[(i + 1) % len(t3)]))

    spans: list[SpanRecord] = []
    children_map: dict[str, list[str]] = {}

    for src, dst in edges:
        children_map.setdefault(src, []).append(dst)

    for trace_idx in range(12):
        tid = f"topo-{num_services}-{trace_idx}"
        span_seq = 0

        def _walk(node: str, parent_id: str | None) -> None:
            nonlocal span_seq

            sid = f"sp-{trace_idx}-{span_seq}"
            span_seq += 1

            spans.append(
                SpanRecord(
                    trace_id=tid,
                    span_id=sid,
                    parent_span_id=parent_id,
                    service=node,
                    endpoint="POST /work" if node == "gateway" else "POST /rpc",
                    status_code=200,
                    start_ns=t0 + trace_idx * 1000 + span_seq,
                    duration_ms=round(6.0 + rng.uniform(0.5, 3.0), 2),
                )
            )

            for ch in children_map.get(node, ()):
                _walk(ch, sid)

        _walk("gateway", None)

    graph = discover_dependency_graph(spans)
    return graph, spans


def build_scale_scenarios(graph: DependencyGraph, seed: int = 42) -> list[ScaleScenario]:
    """Build deterministic single, cascading, compound, benign, and OOD ambiguous scenarios."""
    rng = random.Random(seed)

    nodes = sorted(n for n in graph.nodes if n != "gateway")
    compute_nodes = [n for n in nodes if n.startswith("compute_")] or nodes[:2]
    leaf_nodes = [n for n in nodes if n.startswith("storage_db_")] or [nodes[-1]]

    edges = sorted(graph.edges.keys())
    deep_edges = [e for e in edges if not e.startswith("gateway->")] or edges

    c0 = compute_nodes[0]
    c1 = compute_nodes[min(1, len(compute_nodes) - 1)]
    c2 = compute_nodes[min(2, len(compute_nodes) - 1)]

    db0 = leaf_nodes[0]
    db1 = leaf_nodes[min(1, len(leaf_nodes) - 1)]

    e0 = rng.choice(deep_edges)
    e1 = deep_edges[min(1, len(deep_edges) - 1)]

    return [
        ScaleScenario("sc-cpu-mid", "cpu_throttle", (c0,)),
        ScaleScenario("sc-cpu-auth", "cpu_throttle", ("auth" if "auth" in graph.nodes else c1,)),
        ScaleScenario("sc-link-delay", "link_delay", (e0,)),
        ScaleScenario("sc-link-loss", "link_delay", (e1,)),
        ScaleScenario("sc-hang-leaf", "service_hang", (db0,)),
        ScaleScenario("sc-hang-mid", "service_hang", (c2,)),
        ScaleScenario("sc-cascade-retry", "cascading_retry", (e0, c1)),
        ScaleScenario("sc-compound-cross", "compound", (e1, db1)),
        ScaleScenario(
            "sc-benign-flash",
            "benign_spike",
            (),
            fault_start_sec=12,
            fault_end_sec=20,
            expected_abstain=True,
        ),
        ScaleScenario("sc-unseen-ambiguous", "unseen_ambiguous", (), expected_abstain=True),
    ]


@dataclass
class _SimulatedEnvironment:
    """Topology-aware closed-loop cluster simulator wired to real Actuator callbacks."""

    graph: DependencyGraph
    scenario: ScaleScenario
    seed: int
    rng: random.Random = field(init=False)

    restored_cpu_targets: set[str] = field(default_factory=set, init=False)
    restarted_targets: set[str] = field(default_factory=set, init=False)
    recent_restart_ts: dict[str, int] = field(default_factory=dict, init=False)
    cache_enabled: bool = field(default=False, init=False)
    timeouts_tuned: bool = field(default=False, init=False)
    load_shed_rps: float | None = field(default=None, init=False)
    collateral_events: int = field(default=0, init=False)
    harmful_action_taken: bool = field(default=False, init=False)
    current_ts: int = field(default=0, init=False)

    gateway_policy: dict[str, Any] = field(
        default_factory=lambda: {
            "max_rps": None,
            "read_cache_fallback": False,
            "circuit_breaker_open": False,
            "auth_timeout_ms": 800.0,
            "compute_timeout_ms": 1200.0,
            "retries": 1,
        },
        init=False,
    )

    compute_policy: dict[str, Any] = field(
        default_factory=lambda: {"storage_timeout_ms": 700.0, "retries": 1},
        init=False,
    )

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)
        self._services = sorted(self.graph.nodes)
        self._edges = sorted(self.graph.edges.keys())
        self._children = {
            n: list(self.graph.children.get(n, []))
            for n in self._services
        }

    def get_policy(self) -> dict[str, Any]:
        return dict(self.gateway_policy)

    def set_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        self.gateway_policy = dict(policy)

        self.cache_enabled = bool(
            self.gateway_policy.get("read_cache_fallback", False)
        )

        self.load_shed_rps = (
            float(self.gateway_policy["max_rps"])
            if self.gateway_policy.get("max_rps") is not None
            else None
        )

        if self.gateway_policy.get("retries") == 0:
            self.timeouts_tuned = True

        return dict(self.gateway_policy)

    def set_compute_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        self.compute_policy = dict(policy)

        if (
            self.compute_policy.get("retries") == 0
            or float(self.compute_policy.get("storage_timeout_ms", 700.0)) <= 450.0
        ):
            self.timeouts_tuned = True

        return dict(self.compute_policy)

    def run(self, argv: list[str], check: bool = True) -> CommandResult:
        if (
            len(argv) >= 4
            and argv[0] == "docker"
            and argv[1] == "compose"
            and argv[2] == "restart"
        ):
            svc = argv[3]
            self.recent_restart_ts[svc] = self.current_ts

            if not (
                self.scenario.category == "service_hang"
                and svc in self.scenario.root_causes
            ):
                self.collateral_events += 1
                self.harmful_action_taken = True
            else:
                self.restarted_targets.add(svc)

            return CommandResult(0, "restarted", "")

        if len(argv) >= 4 and argv[0] == "docker" and argv[1] == "update":
            svc = argv[-1].removeprefix("nexus-")
            cpus = float(argv[3]) if len(argv) >= 5 else 0.75

            if cpus >= 0.65:
                self.restored_cpu_targets.add(svc)
            else:
                self.restored_cpu_targets.discard(svc)

            if self.scenario.category not in {
                "cpu_throttle",
                "cascading_retry",
                "compound",
            }:
                self.collateral_events += 1

            return CommandResult(0, "updated", "")

        return CommandResult(0, "", "")

    def emit_ticks(self, ts_sec: int) -> list[MetricTick]:
        self.current_ts = ts_sec
        sc = self.scenario

        fault_active = (
            sc.fault_start_sec <= ts_sec <= sc.fault_end_sec
            and bool(
                sc.root_causes
                or sc.category in {"benign_spike", "unseen_ambiguous"}
            )
        )

        base_rps = 16.0

        if sc.category == "benign_spike" and fault_active:
            base_rps = 36.0
        elif self.load_shed_rps is not None:
            base_rps = min(base_rps, self.load_shed_rps)

        own_lat: dict[str, float] = {
            s: 6.0 + self.rng.uniform(-0.8, 0.8)
            for s in self._services
        }

        own_err: dict[str, float] = {s: 0.0 for s in self._services}
        svc_rps: dict[str, float] = {s: base_rps for s in self._services}

        link_rtt: dict[str, float] = {
            e: 1.5 + self.rng.uniform(-0.2, 0.2)
            for e in self._edges
        }

        link_drop: dict[str, float] = {e: 0.0 for e in self._edges}

        if fault_active:
            if sc.category == "cpu_throttle":
                rc = sc.root_causes[0]

                if rc not in self.restored_cpu_targets:
                    shed_relief = 0.45 if self.load_shed_rps is not None else 1.0
                    own_lat[rc] += 210.0 * shed_relief
                    own_err[rc] = 0.14 * shed_relief

            elif sc.category == "link_delay":
                edge = sc.root_causes[0]

                if not self.cache_enabled:
                    link_rtt[edge] += 185.0
                    link_drop[edge] = 28.0 if not self.timeouts_tuned else 10.0
                else:
                    link_rtt[edge] += 12.0
                    link_drop[edge] = 1.5

            elif sc.category == "service_hang":
                rc = sc.root_causes[0]

                if rc not in self.restarted_targets:
                    svc_rps[rc] = 0.0

                    for p in self.graph.parents.get(rc, []):
                        own_err[p] = 0.55 if not self.cache_enabled else 0.12
                        own_lat[p] += 140.0 if not self.cache_enabled else 25.0

            elif sc.category == "cascading_retry":
                e0, c1 = sc.root_causes

                if not self.cache_enabled:
                    link_rtt[e0] += 140.0
                    link_drop[e0] = 22.0

                if (
                    c1 not in self.restored_cpu_targets
                    and not self.timeouts_tuned
                    and not self.cache_enabled
                ):
                    own_lat[c1] += 160.0
                    own_err[c1] = 0.18

            elif sc.category == "compound":
                e1, db1 = sc.root_causes

                if not self.cache_enabled:
                    link_rtt[e1] += 150.0
                    link_drop[e1] = 24.0

                if db1 not in self.restored_cpu_targets and not self.cache_enabled:
                    own_lat[db1] += 170.0
                    own_err[db1] = 0.22

            elif sc.category == "benign_spike":
                for s in self._services:
                    own_lat[s] += 8.0 + self.rng.uniform(0.0, 4.0)

            elif sc.category == "unseen_ambiguous":
                peers = [
                    s for s in self._services
                    if s.startswith("compute_")
                ][:2]

                for p in peers:
                    own_lat[p] += 28.0
                    own_err[p] = 0.04

        for svc, r_ts in list(self.recent_restart_ts.items()):
            if 0 <= ts_sec - r_ts <= 1:
                own_lat[svc] += 130.0
                own_err[svc] = max(
                    own_err[svc],
                    0.30 if svc not in self.restarted_targets else 0.12,
                )

        total_lat: dict[str, float] = {}
        total_err: dict[str, float] = {}

        def _eval(node: str) -> tuple[float, float]:
            if node in total_lat:
                return total_lat[node], total_err[node]

            lat = own_lat[node]
            err = own_err[node]
            child_lats: list[float] = []

            for ch in self._children.get(node, ()):
                ch_lat, ch_err = _eval(ch)
                eid = f"{node}->{ch}"
                w = self.graph.edge_weight(node, ch) or 1.0

                child_lats.append(
                    w * (
                        ch_lat
                        + 1.8 * max(0.0, link_rtt.get(eid, 1.5) - 1.5)
                    )
                )

                err = max(
                    err,
                    min(1.0, ch_err + link_drop.get(eid, 0.0) / 120.0),
                )

            if child_lats:
                lat += (
                    max(child_lats)
                    + 0.06 * (sum(child_lats) - max(child_lats))
                )

            if self.cache_enabled and node == "gateway":
                lat = 0.30 * lat + 0.70 * 18.0
                err *= 0.20

            total_lat[node] = lat
            total_err[node] = min(1.0, err)

            return total_lat[node], total_err[node]

        _eval("gateway")

        for s in self._services:
            _eval(s)

        ticks: list[MetricTick] = []

        for s in self._services:
            p95 = round(max(1.0, total_lat[s]), 2)
            inflight_est = max(0, round(svc_rps[s] * (p95 / 1000.0)))

            cpu_est = round(
                min(
                    100.0,
                    12.0 + 0.5 * svc_rps[s] + (
                        35.0 if own_lat[s] > 80.0 else 0.0
                    ),
                ),
                2,
            )

            ticks.append(
                MetricTick(
                    ts_sec=ts_sec,
                    entity_id=s,
                    entity_type="service",
                    rps=round(svc_rps[s], 2),
                    error_rate=round(total_err[s], 4),
                    p50_ms=round(p95 * 0.65, 2),
                    p95_ms=p95,
                    p99_ms=round(p95 * 1.15, 2),
                    inflight=inflight_est,
                    cpu_pct=cpu_est,
                    mem_mb=44.0,
                )
            )

        for e in self._edges:
            src, dst = e.split("->", 1)

            edge_lat = round(
                total_lat.get(dst, 10.0)
                + max(0.0, link_rtt[e] - 1.5),
                2,
            )

            edge_rps = round(
                min(
                    svc_rps.get(src, base_rps),
                    svc_rps.get(dst, base_rps),
                ),
                2,
            )

            ticks.append(
                MetricTick(
                    ts_sec=ts_sec,
                    entity_id=e,
                    entity_type="link",
                    rps=edge_rps,
                    error_rate=round(
                        min(
                            1.0,
                            link_drop[e] / 100.0 + total_err.get(dst, 0.0),
                        ),
                        4,
                    ),
                    p50_ms=round(edge_lat * 0.65, 2),
                    p95_ms=edge_lat,
                    p99_ms=round(edge_lat * 1.15, 2),
                    inflight=max(0, round(edge_rps * (edge_lat / 1000.0))),
                    cpu_pct=0.0,
                    mem_mb=0.0,
                    rtt_ms=round(link_rtt[e], 3),
                    packet_drop_pct=round(link_drop[e], 2),
                )
            )

        return ticks


def _make_actuator(env: _SimulatedEnvironment) -> Actuator:
    return Actuator(
        policy_client=env,
        runner=env,
        dry_run=False,
        allowed_services=frozenset(env.graph.nodes),
    )


def run_mode_on_topology(
    num_services: int,
    mode: ControllerMode,
    seed: int = 42,
    profile: HardenedPolicyProfile | None = None,
    *,
    debug: bool = False,
) -> ModeBenchmarkSummary:
    """Run all Stage 6 scenarios on an N-service DAG for a single controller mode."""
    graph, spans = build_scale_topology(num_services=num_services, seed=seed)
    scenarios = build_scale_scenarios(graph, seed=seed)

    ac1_hits = 0
    ac3_hits = 0
    rca_denom = 0
    remediable_total = 0
    recovered_count = 0

    mttr_vals: list[float] = []
    collateral_count = 0
    unnecessary_count = 0
    unnecessary_denom = 0
    abstain_correct = 0
    abstain_denom = 0
    all_cycle_ms: list[float] = []

    for idx, sc in enumerate(scenarios):
        env = _SimulatedEnvironment(
            graph=graph,
            scenario=sc,
            seed=seed + idx * 17,
        )

        actuator = _make_actuator(env)

        ctrl = NexusClosedLoopController(
            experiment_id=f"{mode.value}-{num_services}-{sc.scenario_id}",
            actuator=actuator,
            mode=mode,
            loop_cfg=LoopConfig(
                pre_window_sec=2,
                settle_sec=2,
                verify_window_sec=2,
                cooldown_sec=3,
            ),
            profile=profile,
            baseline_window_sec=8,
            graph=graph,
        )

        ctrl.ingest_spans(spans)

        diag_recorded = False
        acted_non_abstain = False

        first_action_ts: int | None = None
        first_healthy_ts: int | None = None

        base_gw_p95: float = 0.0

        diagnosis_top1: str | None = None
        diagnosis_top3: list[str] = []
        diagnosis_ts: int | None = None
        diagnosis_candidates: list[dict[str, Any]] = []
        diagnosis_telemetry: list[dict[str, Any]] = []

        executed_actions: list[dict[str, Any]] = []

        last_gw_error: float | None = None
        last_gw_p95: float | None = None
        slo_p95_cap: float = 120.0

        for ts in range(sc.duration_sec):
            ticks = env.emit_ticks(ts)
            gw = next(t for t in ticks if t.entity_id == "gateway")

            if ts < 8:
                base_gw_p95 = max(base_gw_p95, gw.p95_ms)

            rep = ctrl.step(ts_sec=ts, ticks_at_ts=ticks)
            all_cycle_ms.append(rep.cycle_ms)

            last_gw_error = gw.error_rate
            last_gw_p95 = gw.p95_ms

            if (
                rep.diagnosis is not None
                and not diag_recorded
                and ts >= sc.fault_start_sec
                and not sc.expected_abstain
                and sc.root_causes
            ):
                rca_denom += 1

                diagnosis_ts = ts

                top1 = rep.diagnosis.top_cause
                top3 = [
                    c.entity_id
                    for c in rep.diagnosis.candidates[:3]
                ]

                diagnosis_top1 = str(top1)
                diagnosis_top3 = [str(c) for c in top3]

                diagnosis_candidates = [
                    {
                        "entity_id": c.entity_id,
                        "entity_type": c.entity_type,
                        "raw_score": c.raw_score,
                        "probability": c.probability,
                        "evidence": c.evidence,
                    }
                    for c in rep.diagnosis.candidates[:5]
                ]

                # Capture the expected root, its direct parents, and
                # the services/links ranked by RCA at diagnosis time.
                watch_ids = set(sc.root_causes)

                for root in sc.root_causes:
                    if "->" in root:
                        src, dst = root.split("->", 1)
                        watch_ids.update((src, dst))
                    else:
                        watch_ids.update(graph.parents.get(root, []))

                watch_ids.update(
                    candidate["entity_id"]
                    for candidate in diagnosis_candidates
                )

                diagnosis_telemetry = [
                    {
                        "entity_id": tick.entity_id,
                        "entity_type": tick.entity_type,
                        "rps": tick.rps,
                        "error_rate": tick.error_rate,
                        "p95_ms": tick.p95_ms,
                        "cpu_pct": tick.cpu_pct,
                        "inflight": tick.inflight,
                        "rtt_ms": tick.rtt_ms,
                        "packet_drop_pct": tick.packet_drop_pct,
                    }
                    for tick in ticks
                    if tick.entity_id in watch_ids
                ]

                if top1 in sc.root_causes:
                    ac1_hits += 1

                if any(rc in top3 for rc in sc.root_causes):
                    ac3_hits += 1

                diag_recorded = True

            for rec in rep.audit_records:
                if (
                    rec.action_type != ActionType.ABSTAIN
                    and rec.state == "executed"
                ):
                    acted_non_abstain = True

                    executed_actions.append(
                        {
                            "action_type": str(rec.action_type),
                            "state": rec.state,
                        }
                    )

                    if first_action_ts is None:
                        first_action_ts = ts

            slo_p95_cap = max(120.0, base_gw_p95 * 1.6)

            if (
                sc.fault_start_sec <= ts <= sc.fault_end_sec
                and acted_non_abstain
                and first_healthy_ts is None
                and gw.error_rate <= 0.05
                and gw.p95_ms <= slo_p95_cap
            ):
                first_healthy_ts = ts

        # Scenario-level debug diagnostics (recorded only when debug=True).
        if debug and mode == ControllerMode.NEXUS_FULL:
            print(
                f"\n[STAGE6-DEBUG] N={num_services}"
                f"\n  Scenario: {sc.scenario_id}"
                f"\n  Category: {sc.category}"
                f"\n  Expected roots: {sc.root_causes}"
                f"\n  Expected abstain: {sc.expected_abstain}"
                f"\n  Diagnosis recorded: {diag_recorded}"
                f"\n  Diagnosis timestamp: {diagnosis_ts}"
                f"\n  Diagnosis top-1: {diagnosis_top1}"
                f"\n  Diagnosis top-3: {diagnosis_top3}"
                f"\n  RCA candidates: {json.dumps(diagnosis_candidates)}"
                f"\n  Diagnosis-time telemetry: {json.dumps(diagnosis_telemetry)}"
                f"\n  Non-abstain action executed: {acted_non_abstain}"
                f"\n  First action timestamp: {first_action_ts}"
                f"\n  First healthy timestamp: {first_healthy_ts}"
                f"\n  Gateway error rate (last tick): {last_gw_error}"
                f"\n  Gateway p95 (last tick): {last_gw_p95}"
                f"\n  Gateway SLO p95 cap: {slo_p95_cap}"
                f"\n  Executed actions: {executed_actions}"
                f"\n"
            )

        if not sc.expected_abstain:
            remediable_total += 1

            if first_healthy_ts is not None:
                recovered_count += 1
                mttr_vals.append(
                    float(max(1, first_healthy_ts - sc.fault_start_sec))
                )

        else:
            unnecessary_denom += 1

            if acted_non_abstain:
                unnecessary_count += 1

            abstain_denom += 1

            if not acted_non_abstain:
                abstain_correct += 1

        if (
            env.harmful_action_taken
            or any(
                r.collateral_degradation
                for r in ctrl.loop.audit_log
            )
        ):
            collateral_count += 1

    all_sorted = sorted(all_cycle_ms) or [0.0]

    p95_idx = min(
        len(all_sorted) - 1,
        math.floor(0.95 * (len(all_sorted) - 1)),
    )

    return ModeBenchmarkSummary(
        num_services=num_services,
        mode=mode.value,
        num_scenarios=len(scenarios),
        rca_ac_at_1=round(ac1_hits / rca_denom, 4) if rca_denom else 0.0,
        rca_ac_at_3=round(ac3_hits / rca_denom, 4) if rca_denom else 0.0,
        recovery_success_rate=round(
            recovered_count / max(1, remediable_total),
            4,
        ),
        mean_mttr_sec=(
            round(sum(mttr_vals) / len(mttr_vals), 2)
            if mttr_vals
            else None
        ),
        collateral_harm_rate=round(
            collateral_count / len(scenarios),
            4,
        ),
        unnecessary_intervention_rate=round(
            unnecessary_count / max(1, unnecessary_denom),
            4,
        ),
        abstain_precision=round(
            abstain_correct / max(1, abstain_denom),
            4,
        ),
        mean_cycle_ms=round(
            sum(all_cycle_ms) / max(1, len(all_cycle_ms)),
            3,
        ),
        max_cycle_ms=round(max(all_cycle_ms), 3),
        p95_cycle_ms=round(all_sorted[p95_idx], 3),
    )


def run_stage6_benchmark(
    service_counts: tuple[int, ...] = (20, 50),
    seed: int = 42,
    out_json: str | Path | None = None,
    *,
    debug: bool = False,
) -> dict[str, Any]:
    """Run all 5 controller modes across 20- and 50-service topologies and harden Stage 5 profile."""
    from eval.red_team import LineageRedTeamSearcher, enumerate_candidate_scenarios

    train_graph, _ = build_scale_topology(
        num_services=20,
        seed=seed + 100,
    )

    rt = LineageRedTeamSearcher(train_graph, seed=seed)
    cands = enumerate_candidate_scenarios(train_graph)[:30]

    outcomes, _ = rt.run_search(
        cands,
        default_blue_profile(),
        budget=20,
    )

    hardened_profile = BlueTeamHardener().harden(
        default_blue_profile(),
        outcomes,
    )

    summaries: list[dict[str, Any]] = []

    for n_svc in service_counts:
        for mode in (
            ControllerMode.B0_PASSIVE,
            ControllerMode.B1_STATIC_RUNBOOK,
            ControllerMode.B2_SYMPTOM_ML,
            ControllerMode.B3_RCA_NO_TWIN,
            ControllerMode.NEXUS_FULL,
        ):
            prof = (
                hardened_profile
                if mode == ControllerMode.NEXUS_FULL
                else None
            )

            summary = run_mode_on_topology(
                num_services=n_svc,
                mode=mode,
                seed=seed,
                profile=prof,
                debug=debug,
            )

            summaries.append(asdict(summary))

    if sys.platform == "win32":
        peak_rss_mb = round(
            psutil.Process().memory_info().peak_wset / (1024.0 * 1024.0),
            2,
        )
    else:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        divisor = (
            1024.0 * 1024.0
            if sys.platform == "darwin"
            else 1024.0
        )

        peak_rss_mb = round(usage / divisor, 2)

    payload: dict[str, Any] = {
        "seed": seed,
        "service_counts": list(service_counts),
        "peak_rss_mb": peak_rss_mb,
        "summaries": summaries,
    }

    if out_json is not None:
        out_path = Path(out_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        out_path.write_text(
            json.dumps(payload, indent=2),
            encoding="utf-8",
        )

    return payload
