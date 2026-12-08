"""Telemetry span parser, causal peer enricher, and 1-second metric aggregator."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from schemas.models import MetricTick, SpanRecord


@dataclass(frozen=True)
class ResourceSample:
    """Point-in-time container resource usage sample."""

    ts_sec: int
    service: str
    cpu_pct: float
    mem_mb: float


@dataclass(frozen=True)
class LinkProbeSample:
    """Active or kernel-derived link health sample for a directed service edge."""

    ts_sec: int
    src: str
    dst: str
    rtt_ms: float
    packet_drop_pct: float = 0.0


def parse_span_lines(lines: list[str]) -> list[SpanRecord]:
    """Extract valid ``SpanRecord`` items from container stdout JSON lines."""
    spans: list[SpanRecord] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        # Handle optional Compose prefix like "nexus-gateway | {...}"
        if not line.startswith("{") and "|" in line:
            line = line.split("|", 1)[1].strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("event") != "span":
            continue
        spans.append(
            SpanRecord(
                trace_id=str(obj["trace_id"]),
                span_id=str(obj["span_id"]),
                parent_span_id=obj.get("parent_span_id"),
                service=str(obj["service"]),
                peer_service=obj.get("peer_service"),
                endpoint=str(obj["endpoint"]),
                status_code=int(obj["status_code"]),
                start_ns=int(obj["start_ns"]),
                duration_ms=float(obj["duration_ms"]),
                retry_attempt=int(obj.get("retry_attempt", 0)),
            )
        )
    return spans


def enrich_peer_services(spans: list[SpanRecord]) -> list[SpanRecord]:
    """Infer ``peer_service`` (caller) by joining ``parent_span_id`` -> parent's ``service``."""
    span_to_service = {s.span_id: s.service for s in spans}
    enriched: list[SpanRecord] = []
    for s in spans:
        peer = s.peer_service
        if peer is None and s.parent_span_id is not None:
            peer = span_to_service.get(s.parent_span_id)
        if peer != s.peer_service:
            enriched.append(s.model_copy(update={"peer_service": peer}))
        else:
            enriched.append(s)
    return enriched


def _summarize_bucket(
    ts_sec: int,
    entity_id: str,
    entity_type: str,
    bucket_spans: list[SpanRecord],
    cpu_pct: float = 0.0,
    mem_mb: float = 0.0,
    rtt_ms: float | None = None,
    packet_drop_pct: float | None = None,
) -> MetricTick:
    count = len(bucket_spans)
    if count > 0:
        durs = np.asarray([s.duration_ms for s in bucket_spans], dtype=float)
        # Server/network failures surface as 5xx or 0; 4xx (e.g., bad client token) is not a service fault.
        errors = sum(1 for s in bucket_spans if s.status_code >= 500 or s.status_code == 0)
        p50 = float(np.percentile(durs, 50))
        p95 = float(np.percentile(durs, 95))
        p99 = float(np.percentile(durs, 99))
        mean_ms = float(np.mean(durs))
        inflight = int(round(count * (mean_ms / 1000.0)))
        err_rate = errors / count
    else:
        p50 = p95 = p99 = 0.0
        inflight = 0
        err_rate = 0.0

    return MetricTick(
        ts_sec=ts_sec,
        entity_id=entity_id,
        entity_type=entity_type,  # type: ignore[arg-type]
        rps=float(count),
        error_rate=round(err_rate, 6),
        p50_ms=round(p50, 3),
        p95_ms=round(p95, 3),
        p99_ms=round(p99, 3),
        inflight=inflight,
        cpu_pct=round(cpu_pct, 2),
        mem_mb=round(mem_mb, 2),
        rtt_ms=round(rtt_ms, 3) if rtt_ms is not None else None,
        packet_drop_pct=round(packet_drop_pct, 3) if packet_drop_pct is not None else None,
    )


def aggregate_1s_ticks(
    spans: list[SpanRecord],
    resources: list[ResourceSample] | None = None,
    link_probes: list[LinkProbeSample] | None = None,
    t_origin_ns: int | None = None,
    duration_sec: int | None = None,
    services: tuple[str, ...] = ("gateway", "auth", "compute", "storage"),
) -> list[MetricTick]:
    """Aggregate raw spans, resource samples, and link probes into aligned 1s MetricTicks."""
    enriched = enrich_peer_services(spans)
    if t_origin_ns is None:
        t_origin_ns = min((s.start_ns for s in enriched), default=0)

    svc_buckets: dict[tuple[int, str], list[SpanRecord]] = defaultdict(list)
    edge_buckets: dict[tuple[int, str], list[SpanRecord]] = defaultdict(list)
    observed_edges: set[str] = set()
    max_ts = 0

    for s in enriched:
        ts = max(0, int((s.start_ns - t_origin_ns) // 1_000_000_000))
        max_ts = max(max_ts, ts)
        svc_buckets[(ts, s.service)].append(s)
        if s.peer_service:
            edge_id = f"{s.peer_service}->{s.service}"
            observed_edges.add(edge_id)
            edge_buckets[(ts, edge_id)].append(s)

    res_map: dict[tuple[int, str], ResourceSample] = {}
    for r in resources or []:
        res_map[(r.ts_sec, r.service)] = r
        max_ts = max(max_ts, r.ts_sec)

    probe_map: dict[tuple[int, str], LinkProbeSample] = {}
    for p in link_probes or []:
        edge_id = f"{p.src}->{p.dst}"
        observed_edges.add(edge_id)
        probe_map[(p.ts_sec, edge_id)] = p
        max_ts = max(max_ts, p.ts_sec)

    end_sec = duration_sec if duration_sec is not None else (max_ts + 1 if enriched or resources or link_probes else 0)
    ticks: list[MetricTick] = []

    for ts in range(end_sec):
        for svc in services:
            r = res_map.get((ts, svc))
            ticks.append(
                _summarize_bucket(
                    ts_sec=ts,
                    entity_id=svc,
                    entity_type="service",
                    bucket_spans=svc_buckets.get((ts, svc), []),
                    cpu_pct=r.cpu_pct if r else 0.0,
                    mem_mb=r.mem_mb if r else 0.0,
                )
            )
        for edge_id in sorted(observed_edges):
            p = probe_map.get((ts, edge_id))
            ticks.append(
                _summarize_bucket(
                    ts_sec=ts,
                    entity_id=edge_id,
                    entity_type="link",
                    bucket_spans=edge_buckets.get((ts, edge_id), []),
                    rtt_ms=p.rtt_ms if p else None,
                    packet_drop_pct=p.packet_drop_pct if p else None,
                )
            )
    return ticks
