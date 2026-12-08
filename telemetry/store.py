"""Parquet + DuckDB storage layer for NEXUS telemetry (isolated from ground truth)."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd

from schemas.models import MetricTick, SpanRecord


class TelemetryStore:
    """Persists and queries spans and 1s MetricTicks as Parquet via DuckDB."""

    def __init__(self, telemetry_dir: str | Path) -> None:
        self.telemetry_dir = Path(telemetry_dir)
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        self.spans_path = self.telemetry_dir / "spans.parquet"
        self.metrics_path = self.telemetry_dir / "metrics_1s.parquet"

    def write_spans(self, spans: list[SpanRecord]) -> Path:
        rows = [s.model_dump() for s in spans]
        df = pd.DataFrame(
            rows,
            columns=[
                "trace_id",
                "span_id",
                "parent_span_id",
                "service",
                "peer_service",
                "endpoint",
                "status_code",
                "start_ns",
                "duration_ms",
                "retry_attempt",
            ],
        )
        with duckdb.connect(":memory:") as conn:
            conn.register("spans_df", df)
            conn.execute(f"COPY spans_df TO '{self.spans_path.as_posix()}' (FORMAT PARQUET)")
        return self.spans_path

    def write_metrics(self, ticks: list[MetricTick]) -> Path:
        rows = [t.model_dump() for t in ticks]
        df = pd.DataFrame(
            rows,
            columns=[
                "ts_sec",
                "entity_id",
                "entity_type",
                "rps",
                "error_rate",
                "p50_ms",
                "p95_ms",
                "p99_ms",
                "inflight",
                "cpu_pct",
                "mem_mb",
                "rtt_ms",
                "packet_drop_pct",
            ],
        )
        with duckdb.connect(":memory:") as conn:
            conn.register("metrics_df", df)
            conn.execute(f"COPY metrics_df TO '{self.metrics_path.as_posix()}' (FORMAT PARQUET)")
        return self.metrics_path

    def load_metrics(self) -> list[MetricTick]:
        if not self.metrics_path.exists():
            return []
        with duckdb.connect(":memory:") as conn:
            cur = conn.execute(
                f"SELECT * FROM read_parquet('{self.metrics_path.as_posix()}') ORDER BY ts_sec, entity_type, entity_id"
            )
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
        return [MetricTick.model_validate(dict(zip(cols, r))) for r in rows]

    def load_spans(self) -> list[SpanRecord]:
        if not self.spans_path.exists():
            return []
        with duckdb.connect(":memory:") as conn:
            cur = conn.execute(
                f"SELECT * FROM read_parquet('{self.spans_path.as_posix()}') ORDER BY start_ns"
            )
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
        return [SpanRecord.model_validate(dict(zip(cols, r))) for r in rows]

    def query(self, sql: str) -> pd.DataFrame:
        """Run an ad-hoc DuckDB SQL query with ``spans`` and ``metrics`` views registered."""
        with duckdb.connect(":memory:") as conn:
            if self.spans_path.exists():
                conn.execute(
                    f"CREATE VIEW spans AS SELECT * FROM read_parquet('{self.spans_path.as_posix()}')"
                )
            if self.metrics_path.exists():
                conn.execute(
                    f"CREATE VIEW metrics AS SELECT * FROM read_parquet('{self.metrics_path.as_posix()}')"
                )
            return conn.execute(sql).fetchdf()
