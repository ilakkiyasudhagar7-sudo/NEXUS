"""Closed-loop remediation finite-state machine with cooldown and rollback."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from control_plane.actuator import ActionExecutionHandle, Actuator
from control_plane.verifier import VerificationResult, VerifierConfig, verify_remediation
from schemas.models import (
    ActionAuditRecord,
    ActionType,
    AnomalyAlert,
    MetricTick,
    RemediationAction,
)


class LoopState(StrEnum):
    IDLE = "idle"
    SETTLING = "settling"
    VERIFYING = "verifying"
    COOLDOWN = "cooldown"


@dataclass(frozen=True)
class LoopConfig:
    """Timing and safety configuration for the closed-loop controller."""

    pre_window_sec: int = 3
    settle_sec: int = 2
    verify_window_sec: int = 3
    cooldown_sec: int = 4
    ban_after_rollback_sec: int = 15
    history_window_sec: int = 12


ActionSelector = Callable[[int, list[MetricTick], list[AnomalyAlert]], RemediationAction | None]


def default_stage2_rule_selector(
    ts_sec: int,
    recent_ticks: list[MetricTick],
    alerts: list[AnomalyAlert],
) -> RemediationAction | None:
    """Simple Stage 2 heuristic selector (baseline before Stage 3 causal RCA)."""
    if not alerts:
        return None
    entities = {a.entity_id for a in alerts}
    signals = {a.signal for a in alerts}

    if "compute->storage" in entities and ("packet_drop_pct" in signals or "rtt_ms" in signals):
        return RemediationAction(
            action_id=f"act-{ts_sec}-{uuid.uuid4().hex[:6]}",
            action_type=ActionType.ENABLE_CACHE_FALLBACK,
            target="gateway",
            params={"enabled": True},
            reason="link_degradation_detected",
            confidence=0.8,
        )
    if "auth" in entities:
        return RemediationAction(
            action_id=f"act-{ts_sec}-{uuid.uuid4().hex[:6]}",
            action_type=ActionType.SHED_LOAD,
            target="gateway",
            params={"max_rps": 10.0},
            reason="auth_degradation_shed_load",
            confidence=0.75,
        )
    if "storage" in entities or "compute" in entities:
        return RemediationAction(
            action_id=f"act-{ts_sec}-{uuid.uuid4().hex[:6]}",
            action_type=ActionType.TUNE_TIMEOUTS,
            target="compute",
            params={"timeout_ms": 400.0, "retries": 0},
            reason="downstream_latency_bound",
            confidence=0.7,
        )
    return RemediationAction(
        action_id=f"act-{ts_sec}-{uuid.uuid4().hex[:6]}",
        action_type=ActionType.SHED_LOAD,
        target="gateway",
        params={"max_rps": 12.0},
        reason="gateway_slo_protection",
        confidence=0.6,
    )


@dataclass
class _PendingAction:
    ts_act: int
    handle: ActionExecutionHandle
    pre_ticks: list[MetricTick]
    pre_err: float
    pre_p95: float


@dataclass
class RemediationLoop:
    """Tick-driven closed-loop controller enforcing settle, verify, rollback, and cooldown."""

    experiment_id: str
    actuator: Actuator
    selector: ActionSelector = default_stage2_rule_selector
    cfg: LoopConfig = field(default_factory=LoopConfig)
    verifier_cfg: VerifierConfig = field(default_factory=VerifierConfig)
    state: LoopState = field(default=LoopState.IDLE, init=False)
    _history: list[MetricTick] = field(default_factory=list, init=False)
    _pending: _PendingAction | None = field(default=None, init=False)
    _cooldown_until: int = field(default=-1, init=False)
    _banned_until: dict[tuple[ActionType, str], int] = field(default_factory=dict, init=False)
    audit_log: list[ActionAuditRecord] = field(default_factory=list, init=False)

    def _ticks_in_range(self, start_sec: int, end_sec: int) -> list[MetricTick]:
        return [t for t in self._history if start_sec <= t.ts_sec <= end_sec]

    def active_bans(self, ts_sec: int) -> set[tuple[ActionType, str]]:
        """Return currently active ``(action_type, target)`` bans following prior rollbacks."""
        return {k for k, until in self._banned_until.items() if ts_sec <= until}

    def step(
        self,
        ts_sec: int,
        ticks_at_ts: list[MetricTick],
        alerts_at_ts: list[AnomalyAlert],
    ) -> list[ActionAuditRecord]:
        """Advance the closed-loop FSM by one 1-second tick."""
        self._history.extend(ticks_at_ts)
        min_keep = ts_sec - self.cfg.history_window_sec
        if self._history and self._history[0].ts_sec < min_keep:
            self._history = [t for t in self._history if t.ts_sec >= min_keep]
        emitted: list[ActionAuditRecord] = []

        if self.state in {LoopState.SETTLING, LoopState.VERIFYING} and self._pending is not None:
            verify_start = self._pending.ts_act + self.cfg.settle_sec
            verify_end = verify_start + self.cfg.verify_window_sec - 1
            if ts_sec < verify_start:
                self.state = LoopState.SETTLING
                return emitted
            if ts_sec < verify_end:
                self.state = LoopState.VERIFYING
                return emitted

            post_ticks = self._ticks_in_range(verify_start, verify_end)
            ver: VerificationResult = verify_remediation(
                pre_ticks=self._pending.pre_ticks,
                post_ticks=post_ticks,
                target_service=self._pending.handle.action.target,
                cfg=self.verifier_cfg,
            )
            rolled_back = False
            state_label: str = "verified_ok"
            if ver.should_rollback and self._pending.handle.reversible:
                rolled_back = self.actuator.rollback(self._pending.handle)
                state_label = "rolled_back"
                ban_key = (self._pending.handle.action.action_type, self._pending.handle.action.target)
                self._banned_until[ban_key] = ts_sec + self.cfg.ban_after_rollback_sec
            elif ver.should_rollback:
                state_label = "rolled_back" if rolled_back else "executed"

            rec = ActionAuditRecord(
                action_id=self._pending.handle.action.action_id,
                experiment_id=self.experiment_id,
                ts_sec=ts_sec,
                action_type=self._pending.handle.action.action_type,
                target=self._pending.handle.action.target,
                params=self._pending.handle.action.params,
                state=state_label,  # type: ignore[arg-type]
                pre_error_rate=ver.pre_error_rate,
                pre_p95_ms=ver.pre_p95_ms,
                post_error_rate=ver.post_error_rate,
                post_p95_ms=ver.post_p95_ms,
                collateral_degradation=ver.collateral_degradation,
                rolled_back=rolled_back,
                notes=ver.reason,
            )
            self.audit_log.append(rec)
            emitted.append(rec)
            self._pending = None
            self._cooldown_until = ts_sec + self.cfg.cooldown_sec
            self.state = LoopState.COOLDOWN
            return emitted

        if self.state == LoopState.COOLDOWN:
            if ts_sec <= self._cooldown_until:
                if alerts_at_ts:
                    rec = ActionAuditRecord(
                        action_id=f"blk-{ts_sec}-{uuid.uuid4().hex[:6]}",
                        experiment_id=self.experiment_id,
                        ts_sec=ts_sec,
                        action_type=ActionType.ABSTAIN,
                        target="none",
                        params={},
                        state="blocked_cooldown",
                        notes=f"cooldown_until_{self._cooldown_until}",
                    )
                    self.audit_log.append(rec)
                    emitted.append(rec)
                return emitted
            self.state = LoopState.IDLE

        # IDLE state: evaluate whether to act on active alerts.
        if not alerts_at_ts:
            return emitted

        recent = self._ticks_in_range(max(0, ts_sec - self.cfg.pre_window_sec), ts_sec)
        candidate = self.selector(ts_sec, recent, alerts_at_ts)
        if candidate is None:
            return emitted

        if candidate.action_type == ActionType.ABSTAIN:
            rec = ActionAuditRecord(
                action_id=candidate.action_id,
                experiment_id=self.experiment_id,
                ts_sec=ts_sec,
                action_type=ActionType.ABSTAIN,
                target=candidate.target,
                params=candidate.params,
                state="abstained",
                notes=candidate.reason,
            )
            self.audit_log.append(rec)
            emitted.append(rec)
            self._cooldown_until = ts_sec + 1
            self.state = LoopState.COOLDOWN
            return emitted

        ban_key = (candidate.action_type, candidate.target)
        if ts_sec <= self._banned_until.get(ban_key, -1):
            rec = ActionAuditRecord(
                action_id=candidate.action_id,
                experiment_id=self.experiment_id,
                ts_sec=ts_sec,
                action_type=ActionType.ABSTAIN,
                target=candidate.target,
                params=candidate.params,
                state="abstained",
                notes=f"banned_after_rollback:{candidate.action_type.value}",
            )
            self.audit_log.append(rec)
            emitted.append(rec)
            self._cooldown_until = ts_sec + 1
            self.state = LoopState.COOLDOWN
            return emitted

        pre_ticks = self._ticks_in_range(max(0, ts_sec - self.cfg.pre_window_sec), ts_sec)
        gw_pre = [t for t in pre_ticks if t.entity_id == "gateway"]
        pre_err = sum(t.error_rate for t in gw_pre) / max(1, len(gw_pre))
        pre_p95 = sum(t.p95_ms for t in gw_pre) / max(1, len(gw_pre))

        handle = self.actuator.execute(candidate)
        self._pending = _PendingAction(
            ts_act=ts_sec,
            handle=handle,
            pre_ticks=pre_ticks,
            pre_err=pre_err,
            pre_p95=pre_p95,
        )
        self.state = LoopState.SETTLING
        rec = ActionAuditRecord(
            action_id=candidate.action_id,
            experiment_id=self.experiment_id,
            ts_sec=ts_sec,
            action_type=candidate.action_type,
            target=candidate.target,
            params=candidate.params,
            state="executed",
            pre_error_rate=round(pre_err, 4),
            pre_p95_ms=round(pre_p95, 2),
            notes=candidate.reason,
        )
        self.audit_log.append(rec)
        emitted.append(rec)
        return emitted


def save_audit_jsonl(records: list[ActionAuditRecord], path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(r.model_dump_json() + "\n")
    return out
