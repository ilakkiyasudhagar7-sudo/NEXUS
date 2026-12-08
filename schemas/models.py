"""Immutable Pydantic v2 schema contracts shared across NEXUS planes."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorkloadProfile(StrEnum):
    STEADY = "steady"
    RAMP = "ramp"
    BENIGN_SPIKE = "benign_spike"


class FaultClass(StrEnum):
    NET_DELAY = "net_delay"
    NET_LOSS = "net_loss"
    NET_BW_CAP = "net_bw_cap"
    NET_PARTITION = "net_partition"
    CPU_THROTTLE = "cpu_throttle"
    MEM_PRESSURE = "mem_pressure"
    SERVICE_PAUSE = "service_pause"


class TargetType(StrEnum):
    LINK = "link"
    SERVICE = "service"


VALID_SERVICES = frozenset({"gateway", "auth", "compute", "storage"})


class WorkloadConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile: WorkloadProfile = WorkloadProfile.STEADY
    base_rps: float = Field(gt=0.0, le=500.0)
    peak_rps: float | None = Field(default=None, gt=0.0, le=1000.0)
    spike_start_sec: int | None = Field(default=None, ge=0)
    spike_duration_sec: int | None = Field(default=None, gt=0)
    read_ratio: float = Field(default=0.3, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_profile_bounds(self) -> WorkloadConfig:
        if self.peak_rps is not None and self.peak_rps < self.base_rps:
            raise ValueError("peak_rps must be >= base_rps")
        if self.profile == WorkloadProfile.BENIGN_SPIKE and (
            self.peak_rps is None
            or self.spike_start_sec is None
            or self.spike_duration_sec is None
        ):
            raise ValueError(
                "benign_spike profile requires peak_rps, spike_start_sec, and spike_duration_sec"
            )
        if self.profile == WorkloadProfile.RAMP and self.peak_rps is None:
            raise ValueError("ramp profile requires peak_rps")
        return self


class FaultSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    fault_class: FaultClass
    target_type: TargetType
    target: str = Field(min_length=1)
    start_sec: int = Field(ge=0)
    duration_sec: int = Field(gt=0)
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_target(self) -> FaultSpec:
        if self.target_type == TargetType.LINK:
            if "->" not in self.target:
                raise ValueError("link target must use 'src->dst' format (e.g., 'compute->storage')")
            src, dst = self.target.split("->", 1)
            if src not in VALID_SERVICES or dst not in VALID_SERVICES or src == dst:
                raise ValueError(f"invalid link endpoints in target: {self.target}")
            if self.fault_class not in {
                FaultClass.NET_DELAY,
                FaultClass.NET_LOSS,
                FaultClass.NET_BW_CAP,
                FaultClass.NET_PARTITION,
            }:
                raise ValueError(f"fault_class {self.fault_class} requires target_type='service'")
        else:
            if self.target not in VALID_SERVICES:
                raise ValueError(f"unknown service target: {self.target}")
            if self.fault_class in {
                FaultClass.NET_DELAY,
                FaultClass.NET_LOSS,
                FaultClass.NET_BW_CAP,
                FaultClass.NET_PARTITION,
            }:
                raise ValueError(f"fault_class {self.fault_class} requires target_type='link'")
        return self


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    experiment_id: str = Field(min_length=1)
    seed: int = 42
    duration_sec: int = Field(gt=0)
    warmup_sec: int = Field(default=10, ge=0)
    workload: WorkloadConfig
    faults: list[FaultSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_schedule(self) -> ExperimentConfig:
        if self.warmup_sec >= self.duration_sec:
            raise ValueError("warmup_sec must be strictly less than duration_sec")
        for f in self.faults:
            if f.start_sec + f.duration_sec > self.duration_sec:
                raise ValueError(
                    f"fault {f.fault_class}@{f.target} exceeds experiment duration_sec={self.duration_sec}"
                )
        return self

    @classmethod
    def from_yaml(cls, path: str | Path) -> ExperimentConfig:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)


class GroundTruthEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str
    experiment_id: str
    fault_class: FaultClass
    target_type: TargetType
    target_id: str
    params: dict[str, Any]
    t_inject_ns: int = Field(gt=0)
    t_clear_ns: int | None = Field(default=None, gt=0)
    cleaned_up: bool = False
    notes: str = ""


class SpanRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    service: str
    peer_service: str | None = None
    endpoint: str
    status_code: int
    start_ns: int
    duration_ms: float = Field(ge=0.0)
    retry_attempt: int = Field(default=0, ge=0)


class MetricTick(BaseModel):
    model_config = ConfigDict(frozen=True)

    ts_sec: int
    entity_id: str
    entity_type: Literal["service", "link"]
    rps: float = Field(ge=0.0)
    error_rate: float = Field(ge=0.0, le=1.0)
    p50_ms: float = Field(ge=0.0)
    p95_ms: float = Field(ge=0.0)
    p99_ms: float = Field(ge=0.0)
    inflight: int = Field(ge=0)
    cpu_pct: float = Field(ge=0.0)
    mem_mb: float = Field(ge=0.0)
    rtt_ms: float | None = Field(default=None, ge=0.0)
    packet_drop_pct: float | None = Field(default=None, ge=0.0, le=100.0)


class AnomalyAlert(BaseModel):
    model_config = ConfigDict(frozen=True)

    alert_id: str
    experiment_id: str
    ts_sec: int
    entity_id: str
    signal: str
    score: float
    threshold: float
    is_anomalous: bool


class ActionType(StrEnum):
    SHED_LOAD = "shed_load"
    ENABLE_CACHE_FALLBACK = "enable_cache_fallback"
    TUNE_TIMEOUTS = "tune_timeouts"
    OPEN_CIRCUIT_BREAKER = "open_circuit_breaker"
    RESTART_SERVICE = "restart_service"
    RESTORE_CPU_QUOTA = "restore_cpu_quota"
    ABSTAIN = "abstain"


class RemediationAction(BaseModel):
    model_config = ConfigDict(frozen=True)

    action_id: str
    action_type: ActionType
    target: str
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class ActionAuditRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    action_id: str
    experiment_id: str
    ts_sec: int
    action_type: ActionType
    target: str
    params: dict[str, Any]
    state: Literal["executed", "verified_ok", "rolled_back", "abstained", "blocked_cooldown"]
    pre_error_rate: float = 0.0
    pre_p95_ms: float = 0.0
    post_error_rate: float | None = None
    post_p95_ms: float | None = None
    collateral_degradation: float = 0.0
    rolled_back: bool = False
    notes: str = ""


class CausalCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    entity_id: str
    entity_type: Literal["service", "link"]
    probability: float = Field(ge=0.0, le=1.0)
    raw_score: float
    evidence: str = ""


class CausalDiagnosis(BaseModel):
    model_config = ConfigDict(frozen=True)

    diagnosis_id: str
    experiment_id: str
    ts_sec: int
    top_cause: str
    fault_domain: Literal["link_network", "service_compute", "service_hang", "unknown"]
    confidence: float = Field(ge=0.0, le=1.0)
    margin: float = Field(ge=0.0, le=1.0)
    entropy_norm: float = Field(ge=0.0, le=1.0)
    abstain: bool
    abstain_reason: str = ""
    candidates: list[CausalCandidate] = Field(default_factory=list)


class TwinPrediction(BaseModel):
    model_config = ConfigDict(frozen=True)

    action_type: ActionType
    target: str
    params: dict[str, Any] = Field(default_factory=dict)
    predicted_p95_ms: float = Field(ge=0.0)
    predicted_p95_low_ms: float = Field(ge=0.0)
    predicted_p95_high_ms: float = Field(ge=0.0)
    predicted_error_rate: float = Field(ge=0.0, le=1.0)
    predicted_collateral: float = Field(ge=0.0)
    uncertainty: float = Field(ge=0.0, le=1.0)
    expected_utility: float
    approved: bool
    rejection_reason: str = ""
