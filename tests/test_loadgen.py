"""Tests for deterministic traffic generator across steady, ramp, and benign_spike."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from loadgen.profiles import generate_schedule, target_rps_at
from loadgen.runner import format_summary_table, run_loadgen
from schemas.models import ExperimentConfig, WorkloadConfig, WorkloadProfile


def test_target_rps_profiles() -> None:
    steady = WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=25.0)
    assert target_rps_at(steady, 0, 20) == 25.0
    assert target_rps_at(steady, 15, 20) == 25.0

    ramp = WorkloadConfig(profile=WorkloadProfile.RAMP, base_rps=10.0, peak_rps=50.0)
    assert target_rps_at(ramp, 0, 20) == pytest.approx(10.0)
    assert target_rps_at(ramp, 10, 20) == pytest.approx(30.0)
    assert target_rps_at(ramp, 20, 20) == pytest.approx(50.0)

    spike = WorkloadConfig(
        profile=WorkloadProfile.BENIGN_SPIKE,
        base_rps=10.0,
        peak_rps=60.0,
        spike_start_sec=5,
        spike_duration_sec=4,
    )
    assert target_rps_at(spike, 4, 20) == 10.0
    assert target_rps_at(spike, 5, 20) == 60.0
    assert target_rps_at(spike, 8, 20) == 60.0
    assert target_rps_at(spike, 9, 20) == 10.0


def test_schedule_is_strictly_reproducible_by_seed() -> None:
    cfg = WorkloadConfig(
        profile=WorkloadProfile.BENIGN_SPIKE,
        base_rps=12.0,
        peak_rps=48.0,
        spike_start_sec=3,
        spike_duration_sec=2,
        read_ratio=0.35,
    )
    s1 = generate_schedule(cfg, seed=99, duration_sec=8)
    s2 = generate_schedule(cfg, seed=99, duration_sec=8)
    s3 = generate_schedule(cfg, seed=100, duration_sec=8)
    assert s1 == s2
    assert s1 != s3
    # Confirm spike window (t in [3, 5)) carries higher density than baseline
    spike_count = sum(1 for r in s1 if 3.0 <= r.offset_sec < 5.0)
    base_count = sum(1 for r in s1 if 0.0 <= r.offset_sec < 2.0)
    assert spike_count > base_count * 2


def test_schedule_respects_write_to_read_lag() -> None:
    cfg = WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=30.0, read_ratio=0.5)
    schedule = generate_schedule(cfg, seed=42, duration_sec=5, min_write_read_lag_sec=1.0)
    first_write: dict[str, float] = {}
    for req in schedule:
        if not req.is_read:
            first_write.setdefault(req.key, req.offset_sec)
        else:
            assert req.key in first_write
            assert req.offset_sec - first_write[req.key] >= 1.0


@pytest.mark.asyncio
async def test_run_loadgen_all_three_profiles_via_mock_transport(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/read/"):
            return httpx.Response(200, json={"key": "k"}, headers={"X-Trace-Id": "t-read"})
        return httpx.Response(200, json={"status": "processed"}, headers={"X-Trace-Id": "t-work"})

    transport = httpx.MockTransport(handler)

    for profile_name, cfg in [
        ("steady", WorkloadConfig(profile=WorkloadProfile.STEADY, base_rps=20.0)),
        ("ramp", WorkloadConfig(profile=WorkloadProfile.RAMP, base_rps=15.0, peak_rps=35.0)),
        (
            "benign_spike",
            WorkloadConfig(
                profile=WorkloadProfile.BENIGN_SPIKE,
                base_rps=15.0,
                peak_rps=45.0,
                spike_start_sec=1,
                spike_duration_sec=1,
            ),
        ),
    ]:
        out_file = tmp_path / f"{profile_name}.jsonl"
        summary = await run_loadgen(
            base_url="http://nexus-test",
            workload=cfg,
            seed=42,
            duration_sec=2,
            output_jsonl=out_file,
            transport=transport,
        )
        assert summary.total_requests > 10
        assert summary.ok_2xx == summary.total_requests
        assert summary.status_4xx == 0
        assert summary.status_5xx == 0
        assert summary.transport_errors == 0
        assert summary.max_ms >= summary.p99_ms >= summary.p50_ms
        assert summary.status_counts == {200: summary.total_requests}
        assert set(summary.per_second_rps.keys()) == {0, 1}
        table = format_summary_table(summary, label=profile_name)
        assert f"NEXUS {profile_name} Summary" in table
        assert "error_rate=0.00%" in table
        lines = out_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == summary.total_requests
        assert json.loads(lines[0])["trace_id"] in {"t-read", "t-work"}


def test_baseline_yaml_configs_are_valid() -> None:
    root = Path(__file__).resolve().parent.parent / "configs"
    for name in ("baseline_steady.yaml", "baseline_ramp.yaml", "baseline_benign_spike.yaml"):
        cfg = ExperimentConfig.from_yaml(root / name)
        assert cfg.faults == []
        assert cfg.duration_sec > cfg.warmup_sec
