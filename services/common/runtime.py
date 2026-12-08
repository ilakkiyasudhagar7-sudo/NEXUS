"""Shared runtime primitives for NEXUS microservices.

Provides deterministic latency/CPU work simulation, bounded concurrency pools,
bounded HTTP client pools with retry/timeout semantics, and trace-context
propagation across hops.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

_trace_id_var: ContextVar[str] = ContextVar("nexus_trace_id", default="")
_span_id_var: ContextVar[str] = ContextVar("nexus_span_id", default="")

logger = logging.getLogger("nexus.service")


def configure_logging(service_name: str) -> None:
    """Configure minimal structured logging for a service container."""
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    root = logging.getLogger("nexus.service")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(os.getenv("NEXUS_LOG_LEVEL", "INFO").upper())
    root.info(json.dumps({"event": "service_init", "service": service_name}))


def current_trace_context() -> tuple[str, str]:
    """Return active (trace_id, span_id) for the current async task."""
    return _trace_id_var.get(), _span_id_var.get()


def deterministic_jitter_ms(
    seed_key: str,
    base_ms: float,
    jitter_ms: float,
) -> float:
    """Compute a reproducible, bounded positive delay in milliseconds.

    Uses a SHA-256 hash of ``seed_key`` (e.g. trace_id + service) so identical
    request IDs under identical configs yield reproducible latency distributions.
    """
    if jitter_ms <= 0:
        return max(0.0, base_ms)
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    unit = int.from_bytes(digest[:8], "big") / float(1 << 64)
    # Center jitter around base_ms within [base_ms - 0.5*jitter, base_ms + 0.5*jitter]
    return max(0.1, base_ms + (unit - 0.5) * jitter_ms)


def _cpu_spin(seed_key: str, cpu_spin_ms: float) -> None:
    """Run bounded synchronous SHA-256 work in a worker thread."""
    deadline = time.perf_counter() + (cpu_spin_ms / 1000.0)
    acc = seed_key.encode("utf-8")
    while time.perf_counter() < deadline:
        acc = hashlib.sha256(acc).digest()


async def simulate_work(
    seed_key: str,
    io_ms: float,
    jitter_ms: float = 0.0,
    cpu_spin_ms: float = 0.0,
) -> None:
    """Simulate realistic async I/O wait plus optional bounded CPU work.

    CPU work runs via ``asyncio.to_thread`` so container CPU throttling
    (--cpus) degrades throughput without stalling the asyncio event loop
    under benign high-RPS bursts.
    """
    if cpu_spin_ms > 0:
        await asyncio.to_thread(_cpu_spin, seed_key, cpu_spin_ms)

    sleep_ms = deterministic_jitter_ms(seed_key, io_ms, jitter_ms)
    if sleep_ms > 0:
        await asyncio.sleep(sleep_ms / 1000.0)


@dataclass
class PoolMetrics:
    """Live concurrency counters for bounded-pool diagnostics."""

    max_concurrent: int
    inflight: int = 0
    rejected_total: int = 0


class BoundedPool:
    """Bounded async semaphore with acquire timeout to model backpressure."""

    def __init__(self, max_concurrent: int, queue_timeout_ms: float) -> None:
        self._sem = asyncio.Semaphore(max_concurrent)
        self._timeout_s = max(0.005, queue_timeout_ms / 1000.0)
        self.metrics = PoolMetrics(max_concurrent=max_concurrent)

    @asynccontextmanager
    async def acquire(self):
        """Acquire a worker slot or raise TimeoutError on pool saturation."""
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self._timeout_s)
        except TimeoutError:
            self.metrics.rejected_total += 1
            raise
        self.metrics.inflight += 1
        try:
            yield
        finally:
            self.metrics.inflight -= 1
            self._sem.release()


class DownstreamClient:
    """Bounded HTTP client with trace propagation and controlled retries."""

    def __init__(
        self,
        service_name: str,
        max_connections: int = 64,
        timeout_ms: float = 800.0,
        max_retries: int = 1,
    ) -> None:
        self.service_name = service_name
        self.timeout_ms = timeout_ms
        self.max_retries = max(0, max_retries)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_ms / 1000.0),
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max(8, max_connections // 2),
            ),
        )

    def configure(self, timeout_ms: float | None = None, max_retries: int | None = None) -> None:
        """Dynamically tune per-request timeout and retry budget."""
        if timeout_ms is not None:
            self.timeout_ms = max(50.0, timeout_ms)
        if max_retries is not None:
            self.max_retries = max(0, min(5, max_retries))

    async def close(self) -> None:
        """Close underlying connection pool cleanly."""
        await self._client.aclose()

    async def request(
        self,
        method: str,
        url: str,
        peer_service: str,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send an HTTP request with trace headers and bounded retries on 5xx/transport error."""
        trace_id, span_id = current_trace_context()
        req_headers = dict(headers or {})
        if trace_id:
            req_headers["X-Trace-Id"] = trace_id
        if span_id:
            req_headers["X-Parent-Span-Id"] = span_id

        last_exc: Exception | None = None
        last_resp: httpx.Response | None = None

        for attempt in range(self.max_retries + 1):
            req_headers["X-Retry-Attempt"] = str(attempt)
            t0 = time.perf_counter_ns()
            try:
                resp = await self._client.request(
                    method,
                    url,
                    json=json_body,
                    headers=req_headers,
                    timeout=self.timeout_ms / 1000.0,
                )
                last_resp = resp
                if resp.status_code < 500 or attempt == self.max_retries:
                    return resp
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    dur_ms = (time.perf_counter_ns() - t0) / 1e6
                    logger.warning(
                        json.dumps(
                            {
                                "event": "downstream_error",
                                "service": self.service_name,
                                "peer": peer_service,
                                "trace_id": trace_id,
                                "attempt": attempt,
                                "duration_ms": round(dur_ms, 3),
                                "error": type(exc).__name__,
                            }
                        )
                    )
                    raise
            # Small deterministic backoff before retry
            await asyncio.sleep(0.01 * (attempt + 1))

        if last_resp is not None:
            return last_resp
        assert last_exc is not None
        raise last_exc


def install_trace_middleware(app: FastAPI, service_name: str) -> None:
    """Attach trace-context extraction and structured span emission middleware."""

    @app.middleware("http")
    async def _trace_middleware(request: Request, call_next) -> Response:
        trace_id = request.headers.get("X-Trace-Id") or uuid.uuid4().hex
        parent_span_id = request.headers.get("X-Parent-Span-Id")
        span_id = uuid.uuid4().hex[:16]
        retry_attempt = int(request.headers.get("X-Retry-Attempt", "0"))

        t_token = _trace_id_var.set(trace_id)
        s_token = _span_id_var.set(span_id)
        start_ns = time.time_ns()
        t0 = time.perf_counter_ns()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
        except Exception as exc:
            logger.error(
                json.dumps(
                    {
                        "event": "unhandled_exception",
                        "service": service_name,
                        "trace_id": trace_id,
                        "span_id": span_id,
                        "error": repr(exc),
                    }
                )
            )
            response = JSONResponse({"detail": "internal_error"}, status_code=500)
        finally:
            duration_ms = (time.perf_counter_ns() - t0) / 1e6
            _trace_id_var.reset(t_token)
            _span_id_var.reset(s_token)

        response.headers["X-Trace-Id"] = trace_id
        response.headers["X-Span-Id"] = span_id

        if request.url.path != "/health":
            route = request.scope.get("route")
            route_path = getattr(route, "path", None) or request.url.path
            logger.info(
                json.dumps(
                    {
                        "event": "span",
                        "trace_id": trace_id,
                        "span_id": span_id,
                        "parent_span_id": parent_span_id,
                        "service": service_name,
                        "endpoint": f"{request.method} {route_path}",
                        "status_code": status_code,
                        "start_ns": start_ns,
                        "duration_ms": round(duration_ms, 3),
                        "retry_attempt": retry_attempt,
                    }
                )
            )
        return response
