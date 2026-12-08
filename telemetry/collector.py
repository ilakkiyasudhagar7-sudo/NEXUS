"""Live Docker Compose telemetry collection helpers (logs, stats, and link probes)."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from schemas.models import MetricTick, SpanRecord
from telemetry.aggregator import (
    LinkProbeSample,
    ResourceSample,
    aggregate_1s_ticks,
    enrich_peer_services,
    parse_span_lines,
)
from telemetry.store import TelemetryStore


def _parse_mem_mb(mem_usage_field: str) -> float:
    """Parse Docker stats MemUsage like '45.6MiB / 160MiB' into MiB float."""
    first = mem_usage_field.split("/", 1)[0].strip()
    m = re.match(r"^([0-9.]+)\s*([KMG]i?B|B)$", first, re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("b",):
        return val / (1024.0 * 1024.0)
    if unit in ("kb", "kib"):
        return val / 1024.0
    if unit in ("mb", "mib"):
        return val
    if unit in ("gb", "gib"):
        return val * 1024.0
    return val


def poll_docker_stats_once(ts_sec: int) -> list[ResourceSample]:
    """Snapshot CPU % and memory MiB across running NEXUS service containers."""
    proc = subprocess.run(
        [
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{json .}}",
            "nexus-gateway",
            "nexus-auth",
            "nexus-compute",
            "nexus-storage",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []

    samples: list[ResourceSample] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        name = str(obj.get("Name", "")).removeprefix("nexus-")
        cpu_str = str(obj.get("CPUPerc", "0%")).rstrip("%").strip() or "0"
        mem_mb = _parse_mem_mb(str(obj.get("MemUsage", "0MiB")))
        samples.append(
            ResourceSample(
                ts_sec=ts_sec,
                service=name,
                cpu_pct=float(cpu_str),
                mem_mb=mem_mb,
            )
        )
    return samples


LINK_PROBE_SCRIPT = """
import json, socket, sys, time
out = {}
for dst in sys.argv[1:]:
    rtts = []
    fails = 0
    for _ in range(2):
        t0 = time.perf_counter()
        try:
            s = socket.create_connection((dst, 8080), timeout=0.6)
            s.close()
            rtts.append(round((time.perf_counter() - t0) * 1000, 3))
        except Exception:
            fails += 1
    rtt = min(rtts) if rtts else 600.0
    out[dst] = [rtt, round(50.0 * fails, 1)]
print(json.dumps(out))
""".strip()


def probe_core_links_once(
    ts_sec: int,
    edges: tuple[tuple[str, str], ...] = (
        ("gateway", "auth"),
        ("gateway", "compute"),
        ("compute", "storage"),
    ),
) -> list[LinkProbeSample]:
    """Measure inter-container TCP handshake RTT across ``nexus_core`` links."""
    by_src: dict[str, list[str]] = {}
    for src, dst in edges:
        by_src.setdefault(src, []).append(dst)

    samples: list[LinkProbeSample] = []
    for src, dsts in by_src.items():
        proc = subprocess.run(
            ["docker", "exec", f"nexus-{src}", "python", "-c", LINK_PROBE_SCRIPT, *dsts],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            for dst in dsts:
                rtt_ms, drop_pct = parsed.get(dst, [600.0, 100.0])
                samples.append(
                    LinkProbeSample(
                        ts_sec=ts_sec,
                        src=src,
                        dst=dst,
                        rtt_ms=float(rtt_ms),
                        packet_drop_pct=float(drop_pct),
                    )
                )
        else:
            for dst in dsts:
                samples.append(
                    LinkProbeSample(ts_sec=ts_sec, src=src, dst=dst, rtt_ms=600.0, packet_drop_pct=100.0)
                )
    return samples


def collect_compose_spans(since_iso: str | None = None) -> list[SpanRecord]:
    """Fetch and parse structured span logs from all 4 Compose services."""
    cmd = ["docker", "compose", "logs", "--no-color", "--no-log-prefix"]
    if since_iso:
        cmd.extend(["--since", since_iso])
    cmd.extend(["gateway", "auth", "compute", "storage"])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to read docker compose logs: {proc.stderr.strip()}")
    return enrich_peer_services(parse_span_lines(proc.stdout.splitlines()))


def build_and_save_telemetry(
    telemetry_dir: str | Path,
    t_origin_ns: int,
    duration_sec: int,
    resources: list[ResourceSample],
    link_probes: list[LinkProbeSample],
    since_iso: str | None = None,
) -> tuple[list[SpanRecord], list[MetricTick]]:
    """Collect Compose spans, aggregate 1s ticks, and persist Parquet files."""
    spans = collect_compose_spans(since_iso=since_iso)
    ticks = aggregate_1s_ticks(
        spans=spans,
        resources=resources,
        link_probes=link_probes,
        t_origin_ns=t_origin_ns,
        duration_sec=duration_sec,
    )
    store = TelemetryStore(telemetry_dir)
    store.write_spans(spans)
    store.write_metrics(ticks)
    return spans, ticks


def poll_loop(
    duration_sec: int,
    t0_mono: float,
    include_link_probes: bool = True,
    stats_fn=poll_docker_stats_once,
    probe_fn=probe_core_links_once,
) -> tuple[list[ResourceSample], list[LinkProbeSample]]:
    """Poll container stats and link probes paced to wall-clock elapsed seconds.

    Stamps each sample with the actual elapsed second ``int(time.monotonic() - t0_mono)``
    at sample time so slow ``docker stats`` calls never skew timestamps backward.
    """
    from concurrent.futures import ThreadPoolExecutor

    resources: list[ResourceSample] = []
    probes: list[LinkProbeSample] = []
    next_tick = 0.5

    with ThreadPoolExecutor(max_workers=2) as pool:
        while next_tick < duration_sec:
            wait = (t0_mono + next_tick) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            elapsed = time.monotonic() - t0_mono
            if elapsed >= duration_sec:
                break
            ts = max(0, min(duration_sec - 1, int(elapsed)))

            fut_stats = pool.submit(stats_fn, ts)
            fut_probe = pool.submit(probe_fn, ts) if include_link_probes else None
            resources.extend(fut_stats.result())
            if fut_probe is not None:
                probes.extend(fut_probe.result())

            # Advance to next 1s boundary after current elapsed time (no drift buildup).
            now_elapsed = time.monotonic() - t0_mono
            next_tick = max(next_tick + 1.0, float(int(now_elapsed)) + 1.5)

    return resources, probes
