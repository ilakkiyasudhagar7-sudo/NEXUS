"""Tests for M1.3 telemetry span parsing, causal peer linking, 1s aggregation, and Parquet store."""

from __future__ import annotations

import json
from pathlib import Path

from telemetry.aggregator import (
    LinkProbeSample,
    ResourceSample,
    aggregate_1s_ticks,
    enrich_peer_services,
    parse_span_lines,
)
from telemetry.collector import LINK_PROBE_SCRIPT, _parse_mem_mb, poll_loop
from telemetry.store import TelemetryStore


def _span_line(
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    service: str,
    endpoint: str,
    status_code: int,
    start_ns: int,
    duration_ms: float,
) -> str:
    return json.dumps(
        {
            "event": "span",
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "service": service,
            "endpoint": endpoint,
            "status_code": status_code,
            "start_ns": start_ns,
            "duration_ms": duration_ms,
            "retry_attempt": 0,
        }
    )


def test_parse_and_enrich_peer_service_from_parent_span() -> None:
    t0 = 1_700_000_000_000_000_000
    lines = [
        'nexus-gateway | {"event": "service_init", "service": "gateway"}',
        "not json noise",
        "nexus-gateway | " + _span_line("tr1", "s_gw", None, "gateway", "POST /work", 200, t0, 42.0),
        "nexus-auth    | " + _span_line("tr1", "s_au", "s_gw", "auth", "POST /verify", 200, t0 + 1_000_000, 8.0),
        "nexus-compute | " + _span_line("tr1", "s_cp", "s_gw", "compute", "POST /process", 200, t0 + 10_000_000, 28.0),
        "nexus-storage | " + _span_line("tr1", "s_st", "s_cp", "storage", "POST /commit", 503, t0 + 15_000_000, 12.0),
    ]
    spans = enrich_peer_services(parse_span_lines(lines))
    assert len(spans) == 4
    by_svc = {s.service: s for s in spans}
    assert by_svc["gateway"].peer_service is None
    assert by_svc["auth"].peer_service == "gateway"
    assert by_svc["compute"].peer_service == "gateway"
    assert by_svc["storage"].peer_service == "compute"


def test_aggregate_1s_ticks_and_parquet_roundtrip(tmp_path: Path) -> None:
    t0 = 1_700_000_000_000_000_000
    lines = [
        _span_line("tr1", "s_gw1", None, "gateway", "POST /work", 200, t0 + 100_000_000, 40.0),
        _span_line("tr1", "s_cp1", "s_gw1", "compute", "POST /process", 200, t0 + 120_000_000, 25.0),
        _span_line("tr1", "s_st1", "s_cp1", "storage", "POST /commit", 200, t0 + 130_000_000, 10.0),
        _span_line("tr2", "s_gw2", None, "gateway", "POST /work", 504, t0 + 1_200_000_000, 700.0),
        _span_line("tr2", "s_cp2", "s_gw2", "compute", "POST /process", 504, t0 + 1_210_000_000, 690.0),
        _span_line("tr2", "s_st2", "s_cp2", "storage", "POST /commit", 503, t0 + 1_220_000_000, 500.0),
    ]
    spans = enrich_peer_services(parse_span_lines(lines))
    resources = [
        ResourceSample(ts_sec=0, service="gateway", cpu_pct=12.5, mem_mb=46.0),
        ResourceSample(ts_sec=1, service="storage", cpu_pct=88.0, mem_mb=62.0),
    ]
    probes = [
        LinkProbeSample(ts_sec=0, src="compute", dst="storage", rtt_ms=0.6, packet_drop_pct=0.0),
        LinkProbeSample(ts_sec=1, src="compute", dst="storage", rtt_ms=155.0, packet_drop_pct=0.0),
    ]
    ticks = aggregate_1s_ticks(
        spans=spans,
        resources=resources,
        link_probes=probes,
        t_origin_ns=t0,
        duration_sec=2,
    )

    store = TelemetryStore(tmp_path / "telemetry")
    store.write_spans(spans)
    store.write_metrics(ticks)

    loaded_spans = store.load_spans()
    loaded_ticks = store.load_metrics()
    assert len(loaded_spans) == 6
    # 2 seconds * (4 services + 2 observed edges: gateway->compute, compute->storage) = 12 ticks
    assert len(loaded_ticks) == 12

    link_t1 = [t for t in loaded_ticks if t.ts_sec == 1 and t.entity_id == "compute->storage"][0]
    assert link_t1.entity_type == "link"
    assert link_t1.rtt_ms == 155.0
    assert link_t1.error_rate == 1.0

    df = store.query("SELECT entity_id, MAX(p95_ms) AS max_p95 FROM metrics GROUP BY entity_id")
    assert set(df["entity_id"]) >= {"gateway", "compute", "storage", "compute->storage"}


def test_parse_mem_mb_units() -> None:
    assert abs(_parse_mem_mb("45.6MiB / 160MiB") - 45.6) < 0.01
    assert abs(_parse_mem_mb("512KiB / 128MiB") - 0.5) < 0.01
    assert abs(_parse_mem_mb("1.0GiB / 2GiB") - 1024.0) < 0.01


def test_link_probe_script_executes_without_syntax_error() -> None:
    import socket
    import subprocess
    import sys

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    script = LINK_PROBE_SCRIPT.replace("8080", str(port))
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, "127.0.0.1", "192.0.2.1"],
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout.strip())
        assert res["127.0.0.1"][1] == 0.0
        assert res["127.0.0.1"][0] < 100.0
        assert res["192.0.2.1"] == [600.0, 100.0]
    finally:
        srv.close()


def test_poll_loop_stamps_wall_clock_seconds_without_drift() -> None:
    import time

    seen_ts: list[int] = []

    def slow_stats(ts_sec: int) -> list[ResourceSample]:
        seen_ts.append(ts_sec)
        time.sleep(0.35)
        return [ResourceSample(ts_sec=ts_sec, service="gateway", cpu_pct=1.0, mem_mb=40.0)]

    t0 = time.monotonic()
    res, probes = poll_loop(
        duration_sec=2,
        t0_mono=t0,
        include_link_probes=False,
        stats_fn=slow_stats,
    )
    assert probes == []
    assert len(res) >= 1
    assert all(0 <= s.ts_sec < 2 for s in res)
    assert time.monotonic() - t0 < 2.6
