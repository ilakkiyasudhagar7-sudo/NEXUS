"""Stage 1 baseline anomaly detector (Rolling Median/MAD + EWMA, poisoning-resistant)."""

from __future__ import annotations

import json
import math
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from schemas.models import AnomalyAlert, MetricTick


@dataclass
class DetectorConfig:
    """Configuration for robust statistical anomaly detection."""

    warmup_ticks: int = 8
    window_size: int = 24
    ewma_alpha: float = 0.4
    z_threshold: float = 4.5
    min_latency_scale_ms: float = 20.0
    min_rtt_scale_ms: float = 12.0
    error_rate_hard_threshold: float = 0.05
    packet_drop_hard_threshold: float = 25.0


@dataclass
class _EntityState:
    baselines: dict[str, deque[float]] = field(default_factory=dict)
    ewma: dict[str, float] = field(default_factory=dict)


class RobustStatisticalDetector:
    """Online 1-second anomaly detector using Rolling Median/MAD and EWMA.

    Deliberately excludes raw ``rps`` and ``cpu_pct`` from triggering alerts on
    their own so benign traffic spikes do not inflate false alarms.
    """

    def __init__(self, experiment_id: str, config: DetectorConfig | None = None) -> None:
        self.experiment_id = experiment_id
        self.cfg = config or DetectorConfig()
        self._states: dict[str, _EntityState] = defaultdict(_EntityState)

    def _update_ewma(self, state: _EntityState, signal: str, value: float) -> float:
        prev = state.ewma.get(signal)
        smoothed = value if prev is None else (self.cfg.ewma_alpha * value + (1.0 - self.cfg.ewma_alpha) * prev)
        state.ewma[signal] = smoothed
        return smoothed

    @staticmethod
    def _robust_z(history: deque[float], value: float, min_scale: float) -> tuple[float, float]:
        arr = np.asarray(history, dtype=float)
        med = float(np.median(arr))
        mad = float(np.median(np.abs(arr - med)))
        # 1.4826 * MAD is consistent estimator of sigma for normal distributions.
        scale = max(1.4826 * mad, min_scale)
        z = (value - med) / scale
        return z, med + 4.5 * scale

    def process_tick(self, tick: MetricTick) -> list[AnomalyAlert]:
        """Evaluate one ``MetricTick`` and return triggered ``AnomalyAlert``s."""
        state = self._states[tick.entity_id]
        alerts: list[AnomalyAlert] = []
        any_anomalous = False

        # Candidate SLO/network health signals:
        # (signal_name, raw_val, min_scale, hard_thresh, use_zscore)
        candidates: list[tuple[str, float, float, float | None, bool]] = [
            ("error_rate", tick.error_rate, 0.01, self.cfg.error_rate_hard_threshold, True),
        ]
        # Only score latency when the entity actually processed traffic in this bucket.
        if tick.rps > 0:
            candidates.append(("p95_ms", tick.p95_ms, self.cfg.min_latency_scale_ms, None, True))
        if tick.rtt_ms is not None:
            candidates.append(("rtt_ms", tick.rtt_ms, self.cfg.min_rtt_scale_ms, None, True))
        if tick.packet_drop_pct is not None:
            candidates.append(
                ("packet_drop_pct", tick.packet_drop_pct, 1.0, self.cfg.packet_drop_hard_threshold, False)
            )

        updates: list[tuple[str, float]] = []
        for sig, raw_val, min_scale, hard_thresh, use_zscore in candidates:
            smoothed = self._update_ewma(state, sig, raw_val)
            hist = state.baselines.setdefault(sig, deque(maxlen=self.cfg.window_size))
            updates.append((sig, raw_val))

            is_anom = False
            score = 0.0
            thresh = self.cfg.z_threshold

            if hard_thresh is not None and raw_val >= hard_thresh:
                is_anom = True
                score = raw_val
                thresh = hard_thresh
            elif use_zscore and len(hist) >= self.cfg.warmup_ticks:
                z, _ = self._robust_z(hist, smoothed, min_scale=min_scale)
                raw_z, _ = self._robust_z(hist, raw_val, min_scale=min_scale)
                score = round(z, 3)
                # Require current raw sample to also be elevated so EWMA decay never emits ghost alerts.
                if math.isfinite(z) and z >= self.cfg.z_threshold and raw_z >= 2.0:
                    is_anom = True

            if is_anom:
                any_anomalous = True
                alerts.append(
                    AnomalyAlert(
                        alert_id=f"{self.experiment_id}-{uuid.uuid4().hex[:8]}",
                        experiment_id=self.experiment_id,
                        ts_sec=tick.ts_sec,
                        entity_id=tick.entity_id,
                        signal=sig,
                        score=round(score, 3),
                        threshold=round(thresh, 3),
                        is_anomalous=True,
                    )
                )

        # Freeze baseline history during anomalies to prevent baseline poisoning.
        if not any_anomalous:
            for sig, raw_val in updates:
                state.baselines[sig].append(raw_val)

        return alerts

    def run_batch(self, ticks: list[MetricTick]) -> list[AnomalyAlert]:
        """Process a time-ordered sequence of ``MetricTick``s."""
        ordered = sorted(ticks, key=lambda t: (t.ts_sec, t.entity_type, t.entity_id))
        all_alerts: list[AnomalyAlert] = []
        for tick in ordered:
            all_alerts.extend(self.process_tick(tick))
        return all_alerts


def save_alerts_jsonl(alerts: list[AnomalyAlert], path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        for a in alerts:
            f.write(a.model_dump_json() + "\n")
    return out


def load_alerts_jsonl(path: str | Path) -> list[AnomalyAlert]:
    p = Path(path)
    if not p.exists():
        return []
    return [
        AnomalyAlert.model_validate(json.loads(line))
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
