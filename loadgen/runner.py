"""Async reproducible traffic generator against NEXUS gateway."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np

from loadgen.profiles import ScheduledRequest, generate_schedule
from schemas.models import WorkloadConfig


@dataclass(frozen=True)
class RequestOutcome:
    ts_sec: int
    endpoint: str
    status_code: int
    latency_ms: float
    trace_id: str | None
    error: str | None


@dataclass(frozen=True)
class LoadgenSummary:
    total_requests: int
    ok_2xx: int
    status_4xx: int
    status_5xx: int
    transport_errors: int
    elapsed_sec: float
    achieved_rps: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    status_counts: dict[int, int]
    per_second_rps: dict[int, int]


async def _send_one(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    req: ScheduledRequest,
    token: str,
    t0_mono: float,
) -> RequestOutcome:
    delay = req.offset_sec - (time.monotonic() - t0_mono)
    if delay > 0:
        await asyncio.sleep(delay)

    headers = {"Authorization": f"Bearer {token}"}
    # Start timer before semaphore acquire to avoid coordinated-omission bias.
    req_start = time.perf_counter_ns()
    ts_sec = max(0, int(time.monotonic() - t0_mono))
    endpoint = f"GET /read/{req.key}" if req.is_read else "POST /work"

    async with sem:
        try:
            if req.is_read:
                resp = await client.get(f"/read/{req.key}", headers=headers)
            else:
                resp = await client.post(
                    "/work",
                    headers=headers,
                    json={"key": req.key, "payload": req.payload, "work_units": req.work_units},
                )
            lat_ms = (time.perf_counter_ns() - req_start) / 1e6
            return RequestOutcome(
                ts_sec=ts_sec,
                endpoint=endpoint,
                status_code=resp.status_code,
                latency_ms=round(lat_ms, 3),
                trace_id=resp.headers.get("x-trace-id"),
                error=None if resp.status_code < 400 else f"http_{resp.status_code}",
            )
        except httpx.HTTPError as exc:
            lat_ms = (time.perf_counter_ns() - req_start) / 1e6
            return RequestOutcome(
                ts_sec=ts_sec,
                endpoint=endpoint,
                status_code=0,
                latency_ms=round(lat_ms, 3),
                trace_id=None,
                error=type(exc).__name__,
            )


def summarize_outcomes(
    outcomes: list[RequestOutcome],
    elapsed_sec: float,
    duration_sec: int | None = None,
) -> LoadgenSummary:
    """Compute latency percentiles, status histogram, and per-second RPS breakdown."""
    latencies = [o.latency_ms for o in outcomes] or [0.0]
    per_sec: dict[int, int] = defaultdict(int)
    if duration_sec is not None:
        for s in range(duration_sec):
            per_sec[s] = 0

    status_counter: Counter[int] = Counter()
    ok_2xx = status_4xx = status_5xx = transport_errors = 0
    for o in outcomes:
        per_sec[o.ts_sec] += 1
        status_counter[o.status_code] += 1
        if o.status_code == 0:
            transport_errors += 1
        elif 200 <= o.status_code < 300:
            ok_2xx += 1
        elif 400 <= o.status_code < 500:
            status_4xx += 1
        elif o.status_code >= 500:
            status_5xx += 1

    arr = np.asarray(latencies, dtype=float)
    return LoadgenSummary(
        total_requests=len(outcomes),
        ok_2xx=ok_2xx,
        status_4xx=status_4xx,
        status_5xx=status_5xx,
        transport_errors=transport_errors,
        elapsed_sec=round(elapsed_sec, 3),
        achieved_rps=round(len(outcomes) / max(0.001, elapsed_sec), 3),
        p50_ms=round(float(np.percentile(arr, 50)), 3),
        p95_ms=round(float(np.percentile(arr, 95)), 3),
        p99_ms=round(float(np.percentile(arr, 99)), 3),
        max_ms=round(float(np.max(arr)), 3),
        status_counts=dict(sorted(status_counter.items())),
        per_second_rps=dict(sorted(per_sec.items())),
    )


def format_summary_table(summary: LoadgenSummary, label: str = "Workload") -> str:
    """Render a concise human-readable terminal report for a workload run."""
    err_count = summary.status_4xx + summary.status_5xx + summary.transport_errors
    err_pct = (100.0 * err_count / summary.total_requests) if summary.total_requests else 0.0
    rps_timeline = " ".join(f"t{s}:{c}" for s, c in summary.per_second_rps.items())
    return "\n".join(
        [
            f"--- NEXUS {label} Summary ---",
            f"Requests   : {summary.total_requests} total | {summary.ok_2xx} 2xx | "
            f"{summary.status_4xx} 4xx | {summary.status_5xx} 5xx | {summary.transport_errors} transport_err "
            f"(error_rate={err_pct:.2f}%)",
            f"Throughput : {summary.achieved_rps:.2f} req/s over {summary.elapsed_sec:.2f}s",
            f"Latency ms : p50={summary.p50_ms:.2f} | p95={summary.p95_ms:.2f} | "
            f"p99={summary.p99_ms:.2f} | max={summary.max_ms:.2f}",
            f"Statuses   : {summary.status_counts}",
            f"Per-sec RPS: [{rps_timeline}]",
        ]
    )


async def run_loadgen(
    base_url: str,
    workload: WorkloadConfig,
    seed: int,
    duration_sec: int,
    token: str = "nexus-token-loadgen",
    max_concurrency: int = 128,
    timeout_sec: float = 2.0,
    output_jsonl: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LoadgenSummary:
    """Execute a deterministic workload schedule against ``base_url``."""
    schedule = generate_schedule(workload, seed=seed, duration_sec=duration_sec)
    sem = asyncio.Semaphore(max_concurrency)
    limits = httpx.Limits(max_connections=max_concurrency, max_keepalive_connections=max_concurrency // 2)

    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(timeout_sec),
        limits=limits,
        transport=transport,
    ) as client:
        t0_mono = time.monotonic()
        tasks = [
            asyncio.create_task(_send_one(client, sem, req, token, t0_mono))
            for req in schedule
        ]
        outcomes = await asyncio.gather(*tasks)
        elapsed = time.monotonic() - t0_mono

    if output_jsonl is not None:
        output_jsonl.parent.mkdir(parents=True, exist_ok=True)
        with output_jsonl.open("w", encoding="utf-8") as f:
            for o in outcomes:
                f.write(json.dumps(o.__dict__) + "\n")

    return summarize_outcomes(outcomes, elapsed, duration_sec=duration_sec)
