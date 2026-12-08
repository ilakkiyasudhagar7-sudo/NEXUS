"""NEXUS Storage Service: bounded stateful KV store with simulated I/O work."""

from __future__ import annotations

import os
from collections import OrderedDict

from common.runtime import (
    BoundedPool,
    configure_logging,
    current_trace_context,
    install_trace_middleware,
    simulate_work,
)
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

SERVICE_NAME = "storage"
MAX_KEYS = int(os.getenv("STORAGE_MAX_KEYS", "20000"))
MAX_CONCURRENT = int(os.getenv("STORAGE_MAX_CONCURRENT", "32"))
QUEUE_TIMEOUT_MS = float(os.getenv("STORAGE_QUEUE_TIMEOUT_MS", "500"))
BASE_IO_MS = float(os.getenv("STORAGE_IO_MS", "4.0"))
JITTER_MS = float(os.getenv("STORAGE_JITTER_MS", "2.0"))

configure_logging(SERVICE_NAME)
app = FastAPI(title="NEXUS Storage", version="0.1.0")
install_trace_middleware(app, SERVICE_NAME)

_pool = BoundedPool(MAX_CONCURRENT, QUEUE_TIMEOUT_MS)
_store: OrderedDict[str, dict] = OrderedDict()


class CommitRequest(BaseModel):
    key: str
    value: str
    work_units: int = 1


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "keys": len(_store),
        "inflight": _pool.metrics.inflight,
        "rejected_total": _pool.metrics.rejected_total,
    }


@app.post("/commit")
async def commit(payload: CommitRequest) -> dict:
    trace_id, _ = current_trace_context()
    try:
        async with _pool.acquire():
            io_wait = BASE_IO_MS * max(1, min(payload.work_units, 5))
            await simulate_work(
                seed_key=f"{trace_id}:{payload.key}:commit",
                io_ms=io_wait,
                jitter_ms=JITTER_MS,
                cpu_spin_ms=0.5,
            )
            _store[payload.key] = {"value": payload.value, "work_units": payload.work_units}
            _store.move_to_end(payload.key)
            while len(_store) > MAX_KEYS:
                _store.popitem(last=False)
            return {"status": "committed", "key": payload.key, "trace_id": trace_id}
    except TimeoutError:
        raise HTTPException(status_code=503, detail="storage_pool_saturated")


@app.get("/fetch/{key}")
async def fetch(key: str) -> dict:
    trace_id, _ = current_trace_context()
    try:
        async with _pool.acquire():
            await simulate_work(
                seed_key=f"{trace_id}:{key}:fetch",
                io_ms=BASE_IO_MS * 0.75,
                jitter_ms=JITTER_MS,
            )
            item = _store.get(key)
            if item is None:
                raise HTTPException(status_code=404, detail="key_not_found")
            return {"key": key, "value": item["value"], "trace_id": trace_id}
    except TimeoutError:
        raise HTTPException(status_code=503, detail="storage_pool_saturated")
