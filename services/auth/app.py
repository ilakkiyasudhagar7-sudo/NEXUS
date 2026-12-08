"""NEXUS Auth Service: deterministic CPU-bounded token verifier."""

from __future__ import annotations

import os

from common.runtime import (
    BoundedPool,
    configure_logging,
    current_trace_context,
    install_trace_middleware,
    simulate_work,
)
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

SERVICE_NAME = "auth"
MAX_CONCURRENT = int(os.getenv("AUTH_MAX_CONCURRENT", "48"))
QUEUE_TIMEOUT_MS = float(os.getenv("AUTH_QUEUE_TIMEOUT_MS", "400"))
CPU_SPIN_MS = float(os.getenv("AUTH_CPU_SPIN_MS", "2.0"))
BASE_IO_MS = float(os.getenv("AUTH_IO_MS", "1.0"))
JITTER_MS = float(os.getenv("AUTH_JITTER_MS", "1.0"))
VALID_PREFIX = os.getenv("AUTH_TOKEN_PREFIX", "nexus-token-")

configure_logging(SERVICE_NAME)
app = FastAPI(title="NEXUS Auth", version="0.1.0")
install_trace_middleware(app, SERVICE_NAME)

_pool = BoundedPool(MAX_CONCURRENT, QUEUE_TIMEOUT_MS)


class VerifyRequest(BaseModel):
    token: str
    client_id: str = "default"


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "inflight": _pool.metrics.inflight,
        "rejected_total": _pool.metrics.rejected_total,
    }


@app.post("/verify")
async def verify(payload: VerifyRequest) -> dict:
    trace_id, _ = current_trace_context()
    try:
        async with _pool.acquire():
            await simulate_work(
                seed_key=f"{trace_id}:{payload.client_id}:verify",
                io_ms=BASE_IO_MS,
                jitter_ms=JITTER_MS,
                cpu_spin_ms=CPU_SPIN_MS,
            )
            if not payload.token.startswith(VALID_PREFIX) or len(payload.token) <= len(VALID_PREFIX):
                raise HTTPException(status_code=401, detail="invalid_token")
            return {"authorized": True, "client_id": payload.client_id, "trace_id": trace_id}
    except TimeoutError:
        raise HTTPException(status_code=503, detail="auth_pool_saturated")
