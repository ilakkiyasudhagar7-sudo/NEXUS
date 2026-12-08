"""Unified NEXUS closed-loop controller and baseline controller modes (B0-B3, NEXUS_full)."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum

from control_plane.actuator import Actuator
from control_plane.detector import DetectorConfig, RobustStatisticalDetector
from control_plane.digital_twin import CounterfactualDigitalTwin, TwinConfig
from control_plane.hardening import HardenedPolicyProfile
from control_plane.rca import CausalGraphRCA, RCAConfig, naive_max_anomaly_rca
from control_plane.remediation_loop import LoopConfig, RemediationLoop
from control_plane.topology import DependencyGraph, discover_dependency_graph
from control_plane.verifier import VerifierConfig
from schemas.models import (
    ActionAuditRecord,
    ActionType,
    AnomalyAlert,
    CausalDiagnosis,
    MetricTick,
    RemediationAction,
    SpanRecord,
    TwinPrediction,
)


class ControllerMode(StrEnum):
    B0_PASSIVE = "B0_passive"
    B1_STATIC_RUNBOOK = "B1_static_runbook"
    B2_SYMPTOM_ML = "B2_symptom_ml"
    B3_RCA_NO_TWIN = "B3_rca_no_twin"
    NEXUS_FULL = "NEXUS_full"


@dataclass(frozen=True)
class ControllerCycleReport:
    ts_sec: int
    alerts: list[AnomalyAlert]
    diagnosis: CausalDiagnosis | None
    twin_predictions: list[TwinPrediction]
    audit_records: list[ActionAuditRecord]
    cycle_ms: float


@dataclass
class NexusClosedLoopController:
    """Closed-loop resilient control plane orchestrating Stages 1 through 5."""

    experiment_id: str
    actuator: Actuator
    mode: ControllerMode = ControllerMode.NEXUS_FULL
    detector_cfg: DetectorConfig | None = None
    rca_cfg: RCAConfig | None = None
    twin_cfg: TwinConfig | None = None
    loop_cfg: LoopConfig = field(default_factory=LoopConfig)
    verifier_cfg: VerifierConfig = field(default_factory=VerifierConfig)
    profile: HardenedPolicyProfile | None = None
    baseline_window_sec: int = 8
    graph: DependencyGraph | None = None

    detector: RobustStatisticalDetector = field(init=False)
    rca: CausalGraphRCA = field(init=False)
    twin: CounterfactualDigitalTwin = field(init=False)
    loop: RemediationLoop = field(init=False)
    cycle_reports: list[ControllerCycleReport] = field(default_factory=list, init=False)
    cycle_times_ms: list[float] = field(default_factory=list, init=False)
    _baseline_ticks: list[MetricTick] = field(default_factory=list, init=False)
    _incident_window: list[MetricTick] = field(default_factory=list, init=False)
    _spans_buffer: list[SpanRecord] = field(default_factory=list, init=False)
    _last_diagnosis: CausalDiagnosis | None = field(default=None, init=False)
    _last_twin_preds: list[TwinPrediction] = field(default_factory=list, init=False)
    _alert_onset_ts: int | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        rca_cfg = self.profile.rca_config if self.profile is not None else self.rca_cfg
        twin_cfg = self.profile.twin_config if self.profile is not None else self.twin_cfg
        self.detector = RobustStatisticalDetector(self.experiment_id, config=self.detector_cfg)
        self.rca = CausalGraphRCA(self.experiment_id, config=rca_cfg)
        self.twin = CounterfactualDigitalTwin(config=twin_cfg)
        self.loop = RemediationLoop(
            experiment_id=self.experiment_id,
            actuator=self.actuator,
            selector=self._select_action,
            cfg=self.loop_cfg,
            verifier_cfg=self.verifier_cfg,
        )

    def ingest_spans(self, spans: list[SpanRecord]) -> DependencyGraph:
        """Build or refresh the dynamic dependency graph from observed spans."""
        if spans:
            self._spans_buffer.extend(spans)
            if len(self._spans_buffer) > 4000:
                self._spans_buffer = self._spans_buffer[-4000:]
            self.graph = discover_dependency_graph(self._spans_buffer)
        elif self.graph is None:
            self.graph = discover_dependency_graph([])
        return self.graph

    def _active_graph(self, ticks_at_ts: list[MetricTick]) -> DependencyGraph:
        if self.graph is not None and (self.graph.nodes or self.graph.edges):
            return self.graph
        # Fallback: infer skeleton edges directly from link tick IDs when no spans were buffered yet.
        synthetic_spans: list[SpanRecord] = []
        edges = [t.entity_id for t in ticks_at_ts if t.entity_type == "link" and "->" in t.entity_id]
        t0 = 1_700_000_000_000_000_000
        for idx, edge in enumerate(edges):
            src, dst = edge.split("->", 1)
            synthetic_spans.append(
                SpanRecord(
                    trace_id=f"skel-{idx}",
                    span_id=f"src-{idx}",
                    parent_span_id=None,
                    service=src,
                    endpoint="CALL",
                    status_code=200,
                    start_ns=t0,
                    duration_ms=10.0,
                )
            )
            synthetic_spans.append(
                SpanRecord(
                    trace_id=f"skel-{idx}",
                    span_id=f"dst-{idx}",
                    parent_span_id=f"src-{idx}",
                    service=dst,
                    endpoint="CALL",
                    status_code=200,
                    start_ns=t0,
                    duration_ms=5.0,
                )
            )
        self.graph = discover_dependency_graph(synthetic_spans)
        return self.graph

    def _select_action(
        self,
        ts_sec: int,
        recent_ticks: list[MetricTick],
        alerts: list[AnomalyAlert],
    ) -> RemediationAction | None:
        self._last_diagnosis = None
        self._last_twin_preds = []

        if self.mode == ControllerMode.B0_PASSIVE or not alerts:
            return None

        if self.mode == ControllerMode.B1_STATIC_RUNBOOK:
            entities = {a.entity_id for a in alerts}
            signals = {a.signal for a in alerts}
            if any("->" in e for e in entities) and ("packet_drop_pct" in signals or "rtt_ms" in signals):
                return RemediationAction(
                    action_id=f"b1-cache-{ts_sec}-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.ENABLE_CACHE_FALLBACK,
                    target="gateway",
                    params={"enabled": True},
                    reason="b1_static_link_rule",
                    confidence=0.7,
                )
            if "auth" in entities:
                return RemediationAction(
                    action_id=f"b1-shed-{ts_sec}-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.SHED_LOAD,
                    target="gateway",
                    params={"max_rps": 10.0},
                    reason="b1_static_auth_shed",
                    confidence=0.65,
                )
            top_ent = max(alerts, key=lambda a: a.score).entity_id
            target = top_ent.split("->", 1)[1] if "->" in top_ent else top_ent
            return RemediationAction(
                action_id=f"b1-restart-{ts_sec}-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.RESTART_SERVICE,
                target=target,
                params={},
                reason="b1_static_service_restart",
                confidence=0.6,
            )

        if self.mode == ControllerMode.B2_SYMPTOM_ML:
            # Chases highest anomaly score entity directly (often the victim upstream caller).
            symptom_target = naive_max_anomaly_rca(alerts)
            if "->" in symptom_target:
                symptom_target = symptom_target.split("->", 1)[0]
            top_score = max((a.score for a in alerts), default=0.0)
            if top_score >= 4.0:
                return RemediationAction(
                    action_id=f"b2-restart-{ts_sec}-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.RESTART_SERVICE,
                    target=symptom_target,
                    params={},
                    reason=f"b2_symptom_max_z:{symptom_target}",
                    confidence=0.65,
                )
            return RemediationAction(
                action_id=f"b2-shed-{ts_sec}-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.SHED_LOAD,
                target="gateway",
                params={"max_rps": 10.0},
                reason=f"b2_symptom_shed:{symptom_target}",
                confidence=0.6,
            )

        graph = self._active_graph(recent_ticks)
        baseline = self._baseline_ticks or recent_ticks
        onset = self._alert_onset_ts if self._alert_onset_ts is not None else ts_sec
        incident = [t for t in recent_ticks if t.ts_sec >= onset] or [
            t for t in recent_ticks if t.ts_sec == ts_sec
        ] or recent_ticks
        diagnosis = self.rca.diagnose(
            ts_sec=ts_sec,
            graph=graph,
            baseline_ticks=baseline,
            incident_ticks=incident,
            alerts=alerts,
        )
        self._last_diagnosis = diagnosis

        if self.mode == ControllerMode.B3_RCA_NO_TWIN:
            # Uses causal RCA top suspect without counterfactual twin risk gating or uncertainty abstention.
            cause = diagnosis.top_cause
            target_svc = cause.split("->", 1)[1] if "->" in cause else cause
            if "->" in cause:
                # Without twin harm check, guesses service restart or aggressive timeout cut on callee.
                return RemediationAction(
                    action_id=f"b3-notwin-{ts_sec}-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.RESTART_SERVICE,
                    target=target_svc,
                    params={},
                    reason=f"b3_rca_direct_restart:{cause}",
                    confidence=diagnosis.confidence,
                )
            if diagnosis.fault_domain == "service_hang":
                return RemediationAction(
                    action_id=f"b3-restart-{ts_sec}-{uuid.uuid4().hex[:6]}",
                    action_type=ActionType.RESTART_SERVICE,
                    target=target_svc,
                    params={},
                    reason=f"b3_rca_hang_restart:{cause}",
                    confidence=diagnosis.confidence,
                )
            return RemediationAction(
                action_id=f"b3-cpu-{ts_sec}-{uuid.uuid4().hex[:6]}",
                action_type=ActionType.RESTORE_CPU_QUOTA,
                target=target_svc,
                params={"cpus": 0.75},
                reason=f"b3_rca_restore_cpu:{cause}",
                confidence=diagnosis.confidence,
            )

        # NEXUS_FULL: epistemic abstention + counterfactual digital twin risk-bounded gating
        action, predictions = self.twin.select_action(
            graph=graph,
            baseline_ticks=baseline,
            incident_ticks=incident,
            diagnosis=diagnosis,
            banned_actions=self.loop.active_bans(ts_sec),
        )
        self._last_twin_preds = predictions
        return action

    def step(
        self,
        ts_sec: int,
        ticks_at_ts: list[MetricTick],
        spans_at_ts: list[SpanRecord] | None = None,
    ) -> ControllerCycleReport:
        """Execute one 1-second closed-loop observation-inference-action cycle."""
        t_start = time.perf_counter()

        if spans_at_ts:
            self.ingest_spans(spans_at_ts)

        alerts: list[AnomalyAlert] = []
        for tick in ticks_at_ts:
            alerts.extend(self.detector.process_tick(tick))

        if alerts and self._alert_onset_ts is None:
            self._alert_onset_ts = ts_sec
        elif not alerts:
            self._alert_onset_ts = None

        if ts_sec < self.baseline_window_sec and not alerts:
            self._baseline_ticks.extend(ticks_at_ts)
            max_base = self.baseline_window_sec * max(16, len(ticks_at_ts) * 2)
            if len(self._baseline_ticks) > max_base:
                self._baseline_ticks = self._baseline_ticks[-max_base:]
        elif not self._baseline_ticks and ts_sec == 0:
            self._baseline_ticks.extend(ticks_at_ts)

        self._last_diagnosis = None
        self._last_twin_preds = []
        audit_records = self.loop.step(ts_sec, ticks_at_ts, alerts)

        cycle_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
        self.cycle_times_ms.append(cycle_ms)
        report = ControllerCycleReport(
            ts_sec=ts_sec,
            alerts=alerts,
            diagnosis=self._last_diagnosis,
            twin_predictions=self._last_twin_preds,
            audit_records=audit_records,
            cycle_ms=cycle_ms,
        )
        self.cycle_reports.append(report)
        return report
