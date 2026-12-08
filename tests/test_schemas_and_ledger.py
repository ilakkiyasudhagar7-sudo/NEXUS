"""Unit tests for NEXUS Pydantic schemas and isolated ground-truth ledger."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from schemas import (
    ExperimentConfig,
    FaultClass,
    FaultSpec,
    GroundTruthEvent,
    GroundTruthLedger,
    TargetType,
    WorkloadConfig,
    WorkloadProfile,
)


def test_valid_experiment_config_and_yaml_roundtrip(tmp_path: Path) -> None:
    yaml_path = tmp_path / "exp.yaml"
    yaml_path.write_text(
        """
experiment_id: exp-001
seed: 123
duration_sec: 60
warmup_sec: 10
workload:
  profile: benign_spike
  base_rps: 20.0
  peak_rps: 80.0
  spike_start_sec: 20
  spike_duration_sec: 10
  read_ratio: 0.4
faults:
  - fault_class: net_delay
    target_type: link
    target: compute->storage
    start_sec: 35
    duration_sec: 15
    params:
      delay_ms: 120
""",
        encoding="utf-8",
    )
    cfg = ExperimentConfig.from_yaml(yaml_path)
    assert cfg.experiment_id == "exp-001"
    assert cfg.workload.profile == WorkloadProfile.BENIGN_SPIKE
    assert cfg.faults[0].target == "compute->storage"


def test_invalid_fault_target_type_mismatch_raises() -> None:
    with pytest.raises(ValidationError):
        FaultSpec(
            fault_class=FaultClass.NET_DELAY,
            target_type=TargetType.SERVICE,
            target="auth",
            start_sec=10,
            duration_sec=5,
        )

    with pytest.raises(ValidationError):
        FaultSpec(
            fault_class=FaultClass.CPU_THROTTLE,
            target_type=TargetType.LINK,
            target="compute->storage",
            start_sec=10,
            duration_sec=5,
        )


def test_benign_spike_requires_spike_params() -> None:
    with pytest.raises(ValidationError):
        WorkloadConfig(profile=WorkloadProfile.BENIGN_SPIKE, base_rps=10.0)


def test_ground_truth_ledger_lifecycle_and_permissions(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = GroundTruthLedger(db_path)
    cfg = ExperimentConfig(
        experiment_id="exp-ledger-1",
        seed=7,
        duration_sec=30,
        warmup_sec=5,
        workload=WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=15.0),
    )
    ledger.record_experiment_start(cfg, started_ns=1_000_000)

    ev = GroundTruthEvent(
        event_id="ev-1",
        experiment_id="exp-ledger-1",
        fault_class=FaultClass.NET_LOSS,
        target_type=TargetType.LINK,
        target_id="compute->storage",
        params={"loss_pct": 15.0},
        t_inject_ns=2_000_000,
    )
    ledger.record_fault_inject(ev)
    ledger.record_fault_clear("ev-1", t_clear_ns=3_000_000, cleaned_up=True, notes="tc qdisc del ok")
    ledger.record_experiment_end("exp-ledger-1", ended_ns=4_000_000)

    events = ledger.list_events("exp-ledger-1")
    assert len(events) == 1
    assert events[0].cleaned_up is True
    assert events[0].t_clear_ns == 3_000_000
    assert events[0].params == {"loss_pct": 15.0}

    if os.name == "posix":
        mode = stat.S_IMODE(db_path.stat().st_mode)
        assert mode == 0o600, f"expected 0600, got {oct(mode)}"
