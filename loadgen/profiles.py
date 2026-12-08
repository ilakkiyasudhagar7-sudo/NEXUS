"""Deterministic traffic schedule generator for NEXUS workload profiles."""

from __future__ import annotations

import random
from dataclasses import dataclass

from schemas.models import WorkloadConfig, WorkloadProfile


@dataclass(frozen=True)
class ScheduledRequest:
    """Single pre-scheduled client request with deterministic payload and offset."""

    offset_sec: float
    is_read: bool
    key: str
    payload: str
    work_units: int


def target_rps_at(cfg: WorkloadConfig, elapsed_sec: float, duration_sec: int) -> float:
    """Compute target arrival rate (req/s) at ``elapsed_sec``."""
    if cfg.profile == WorkloadProfile.STEADY:
        return cfg.base_rps

    if cfg.profile == WorkloadProfile.RAMP:
        assert cfg.peak_rps is not None
        frac = min(1.0, max(0.0, elapsed_sec / max(1.0, float(duration_sec))))
        return cfg.base_rps + frac * (cfg.peak_rps - cfg.base_rps)

    # BENIGN_SPIKE
    assert (
        cfg.peak_rps is not None
        and cfg.spike_start_sec is not None
        and cfg.spike_duration_sec is not None
    )
    spike_end = cfg.spike_start_sec + cfg.spike_duration_sec
    if cfg.spike_start_sec <= elapsed_sec < spike_end:
        return cfg.peak_rps
    return cfg.base_rps


def generate_schedule(
    cfg: WorkloadConfig,
    seed: int,
    duration_sec: int,
    key_space: int = 200,
    min_write_read_lag_sec: float = 1.0,
) -> list[ScheduledRequest]:
    """Generate a reproducible non-homogeneous Poisson request schedule.

    Keys become eligible for ``GET /read`` only after ``min_write_read_lag_sec``
    has elapsed since their first ``POST /work`` offset, preventing spurious 404s
    under normal concurrent load.
    """
    rng = random.Random(seed)
    schedule: list[ScheduledRequest] = []
    first_write_time: dict[str, float] = {}
    readable_keys: list[str] = []

    for sec in range(duration_sec):
        rps = target_rps_at(cfg, float(sec), duration_sec)
        # Sample inter-arrival offsets inside [sec, sec + 1)
        t = float(sec)
        end = float(sec + 1)
        while True:
            t += rng.expovariate(rps)
            if t >= end:
                break

            # Promote keys whose initial write had enough time to commit.
            for k, wt in list(first_write_time.items()):
                if t - wt >= min_write_read_lag_sec:
                    readable_keys.append(k)
                    del first_write_time[k]

            is_read = bool(readable_keys) and (rng.random() < cfg.read_ratio)
            if is_read:
                key = rng.choice(readable_keys)
            else:
                key = f"k-{rng.randrange(key_space)}"
                if key not in first_write_time and key not in readable_keys:
                    first_write_time[key] = t
            schedule.append(
                ScheduledRequest(
                    offset_sec=round(t, 6),
                    is_read=is_read,
                    key=key,
                    payload=f"v-{rng.randrange(1_000_000)}",
                    work_units=1 + (rng.randrange(10) == 0),  # 10% heavier items
                )
            )
    return schedule
