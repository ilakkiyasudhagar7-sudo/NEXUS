"""NEXUS Compute Service: bounded business-logic worker calling Storage."""

from __future__ import annotations

import hashlib
import os
from contextlib import asynccontextmanager

import httpx
from common.runtime import (
    BoundedPool,
    DownstreamClient,
    configure_logging,
    current_trace_context,
    install_trace_middleware,
    simulate_work,
)
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

SERVICE_NAME = "compute"
STORAGE_URL = os.getenv("STORAGE_URL", "http://storage:8080")
MAX_CONCURRENT = int(os.getenv("COMPUTE_MAX_CONCURRENT", "32"))
QUEUE_TIMEOUT_MS = float(os.getenv("COMPUTE_QUEUE_TIMEOUT_MS", "500"))
CPU_SPIN_MS = float(os.getenv("COMPUTE_CPU_SPIN_MS", "2.5"))
BASE_IO_MS = float(os.getenv("COMPUTE_IO_MS", "3.0"))
JITTER_MS = float(os.getenv("COMPUTE_JITTER_MS", "2.0"))
DOWNSTREAM_TIMEOUT_MS = float(os.getenv("COMPUTE_DOWNSTREAM_TIMEOUT_MS", "700"))
DOWNSTREAM_RETRIES = int(os.getenv("COMPUTE_DOWNSTREAM_RETRIES", "1"))

configure_logging(SERVICE_NAME)
_pool = BoundedPool(MAX_CONCURRENT, QUEUE_TIMEOUT_MS)
_client: DownstreamClient | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _client
    _client = DownstreamClient(
        service_name=SERVICE_NAME,
        max_connections=MAX_CONCURRENT * 2,
        timeout_ms=DOWNSTREAM_TIMEOUT_MS,
        max_retries=DOWNSTREAM_RETRIES,
    )
    try:
        yield
    finally:
        if _client is not None:
            await _client.close()


app = FastAPI(title="NEXUS Compute", version="0.1.0", lifespan=lifespan)
install_trace_middleware(app, SERVICE_NAME)


class ProcessRequest(BaseModel):
    key: str
    payload: str
    work_units: int = 1


class ComputePolicy(BaseModel):
    storage_timeout_ms: float = Field(default=DOWNSTREAM_TIMEOUT_MS, ge=50.0, le=5000.0)
    retries: int = Field(default=DOWNSTREAM_RETRIES, ge=0, le=5)


@app.post("/_policy")
async def update_policy(policy: ComputePolicy) -> dict:
    if _client is not None:
        _client.configure(timeout_ms=policy.storage_timeout_ms, max_retries=policy.retries)
    return policy.model_dump()


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "inflight": _pool.metrics.inflight,
        "rejected_total": _pool.metrics.rejected_total,
    }


@app.post("/process")
async def process(req: ProcessRequest) -> dict:
    assert _client is not None
    trace_id, _ = current_trace_context()
    try:
        async with _pool.acquire():
            await simulate_work(
                seed_key=f"{trace_id}:{req.key}:process",
                io_ms=BASE_IO_MS,
                jitter_ms=JITTER_MS,
                cpu_spin_ms=CPU_SPIN_MS * max(1, min(req.work_units, 4)),
            )
            digest = hashlib.sha256(f"{req.key}:{req.payload}".encode()).hexdigest()[:16]
            try:
                resp = await _client.request(
                    "POST",
                    f"{STORAGE_URL}/commit",
                    peer_service="storage",
                    json_body={"key": req.key, "value": digest, "work_units": req.work_units},
                )
            except httpx.TimeoutException:
                raise HTTPException(status_code=504, detail="storage_timeout")
            except httpx.HTTPError:
                raise HTTPException(status_code=502, detail="storage_unreachable")

            if resp.status_code >= 500:
                raise HTTPException(status_code=503, detail="storage_error")
            if resp.status_code >= 400:
                raise HTTPException(status_code=resp.status_code, detail=resp.text)

            return {"status": "processed", "key": req.key, "digest": digest, "trace_id": trace_id}
    except TimeoutError:
        raise HTTPException(status_code=503, detail="compute_pool_saturated")


@app.get("/query/{key}")
async def query(key: str) -> dict:
    assert _client is not None
    trace_id, _ = current_trace_context()
    try:
        async with _pool.acquire():
            await simulate_work(
                seed_key=f"{trace_id}:{key}:query",
                io_ms=BASE_IO_MS * 0.5,
                jitter_ms=JITTER_MS,
                cpu_spin_ms=0.5,
            )
            try:
                resp = await _client.request(
                    "GET",
                    f"{STORAGE_URL}/fetch/{key}",
                    peer_service="storage",
                )
            except httpx.TimeoutException:
                raise HTTPException(status_code=504, detail="storage_timeout")
            except httpx.HTTPError:
                raise HTTPException(status_code=502, detail="storage_unreachable")

            if resp.status_code == 404:
                raise HTTPException(status_code=404, detail="key_not_found")
            if resp.status_code >= 500:
                raise HTTPException(status_code=503, detail="storage_error")

            data = resp.json()
            data["trace_id"] = trace_id
            return data
    except TimeoutError:
        raise HTTPException(status_code=503, detail="compute_pool_saturated")
