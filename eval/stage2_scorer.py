"""Stage 2 offline evaluator measuring MTTR, Recovery Success, Rollbacks, and Collateral."""

from __future__ import annotations

from dataclasses import dataclass

from schemas.models import ActionAuditRecord, GroundTruthEvent, MetricTick


@dataclass(frozen=True)
class Stage2EvalReport:
    experiment_id: str
    total_faults: int
    recovered_faults: int
    recovery_success_rate: float
    mttr_sec: float | None
    actions_executed: int
    actions_verified_ok: int
    actions_rolled_back: int
    abstained_count: int
    oscillation_violations: int
    collateral_damage_area: float


def compute_stage2_metrics(
    experiment_id: str,
    t_origin_ns: int,
    duration_sec: int,
    events: list[GroundTruthEvent],
    ticks: list[MetricTick],
    audit_records: list[ActionAuditRecord],
    slo_p95_ms: float = 120.0,
    slo_error_rate: float = 0.05,
    min_settle_gap_sec: int = 2,
) -> Stage2EvalReport:
    """Score closed-loop recovery speed, rollback discipline, oscillation, and collateral."""
    gw_by_sec = {t.ts_sec: t for t in ticks if t.entity_id == "gateway"}
    svc_by_sec: dict[int, list[MetricTick]] = {}
    for t in ticks:
        if t.entity_type == "service" and t.entity_id != "gateway":
            svc_by_sec.setdefault(t.ts_sec, []).append(t)

    recovered = 0
    mttrs: list[float] = []

    for ev in events:
        inj_s = max(0, int((ev.t_inject_ns - t_origin_ns) // 1_000_000_000))
        end_ns = ev.t_clear_ns if ev.t_clear_ns is not None else (t_origin_ns + duration_sec * 1_000_000_000)
        end_s = max(inj_s, int((end_ns - t_origin_ns) // 1_000_000_000))

        breach_s = None
        restore_s = None
        for s in range(inj_s, min(duration_sec, end_s + 5)):
            t = gw_by_sec.get(s)
            if t is None:
                continue
            breached = t.error_rate > slo_error_rate or t.p95_ms > slo_p95_ms
            if breach_s is None and breached:
                breach_s = s
            elif breach_s is not None and not breached:
                # Require 2 consecutive healthy seconds for true restoration.
                nxt = gw_by_sec.get(s + 1)
                if nxt is not None and nxt.error_rate <= slo_error_rate and nxt.p95_ms <= slo_p95_ms:
                    restore_s = s
                    break

        if breach_s is not None and restore_s is not None:
            recovered += 1
            mttrs.append(float(restore_s - breach_s))
        elif breach_s is None:
            # Fault did not breach SLOs (already mitigated or absorbed)
            recovered += 1
            mttrs.append(0.0)

    executed = [r for r in audit_records if r.state == "executed"]
    verified_ok = [r for r in audit_records if r.state == "verified_ok"]
    rolled_back = [r for r in audit_records if r.rolled_back]
    abstained = [r for r in audit_records if r.state == "abstained"]

    # Check oscillation: consecutive 'executed' records closer than min_settle_gap_sec
    oscillations = 0
    for i in range(1, len(executed)):
        if (executed[i].ts_sec - executed[i - 1].ts_sec) < min_settle_gap_sec:
            oscillations += 1

    # Integrated collateral SLO-violation area across internal healthy services
    collateral_area = sum(r.collateral_degradation for r in audit_records)
    # Also include excess internal error ticks right after an action
    act_secs = {r.ts_sec for r in executed}
    for act_s in act_secs:
        for s in range(act_s, min(duration_sec, act_s + 3)):
            for t in svc_by_sec.get(s, []):
                if t.error_rate > slo_error_rate:
                    collateral_area += (t.error_rate - slo_error_rate)

    return Stage2EvalReport(
        experiment_id=experiment_id,
        total_faults=len(events),
        recovered_faults=recovered,
        recovery_success_rate=round(recovered / len(events), 4) if events else 1.0,
        mttr_sec=round(sum(mttrs) / len(mttrs), 3) if mttrs else None,
        actions_executed=len(executed),
        actions_verified_ok=len(verified_ok),
        actions_rolled_back=len(rolled_back),
        abstained_count=len(abstained),
        oscillation_violations=oscillations,
        collateral_damage_area=round(collateral_area, 4),
    )
