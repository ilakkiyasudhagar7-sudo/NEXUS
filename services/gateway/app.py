"""NEXUS Gateway Service: edge API orchestrating Auth and Compute with runtime policy hooks."""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any

import httpx
from common.runtime import (
    BoundedPool,
    DownstreamClient,
    configure_logging,
    current_trace_context,
    install_trace_middleware,
)
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

SERVICE_NAME = "gateway"
AUTH_URL = os.getenv("AUTH_URL", "http://auth:8080")
COMPUTE_URL = os.getenv("COMPUTE_URL", "http://compute:8080")
MAX_CONCURRENT = int(os.getenv("GATEWAY_MAX_CONCURRENT", "64"))
QUEUE_TIMEOUT_MS = float(os.getenv("GATEWAY_QUEUE_TIMEOUT_MS", "500"))
AUTH_TIMEOUT_MS = float(os.getenv("GATEWAY_AUTH_TIMEOUT_MS", "500"))
COMPUTE_TIMEOUT_MS = float(os.getenv("GATEWAY_COMPUTE_TIMEOUT_MS", "1200"))
DOWNSTREAM_RETRIES = int(os.getenv("GATEWAY_DOWNSTREAM_RETRIES", "1"))

configure_logging(SERVICE_NAME)
_pool = BoundedPool(MAX_CONCURRENT, QUEUE_TIMEOUT_MS)
_auth_client: DownstreamClient | None = None
_compute_client: DownstreamClient | None = None
_read_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
_MAX_CACHE = 5000


class GatewayPolicy(BaseModel):
    max_rps: float | None = Field(default=None, gt=0.0, le=500.0)
    auth_timeout_ms: float = Field(default=AUTH_TIMEOUT_MS, ge=50.0, le=5000.0)
    compute_timeout_ms: float = Field(default=COMPUTE_TIMEOUT_MS, ge=50.0, le=5000.0)
    retries: int = Field(default=DOWNSTREAM_RETRIES, ge=0, le=5)
    circuit_breaker_open: bool = False
    read_cache_fallback: bool = False


class _TokenBucket:
    def __init__(self) -> None:
        self.tokens = 100.0
        self.last_t = time.monotonic()

    def allow(self, max_rps: float | None) -> bool:
        if max_rps is None:
            return True
        now = time.monotonic()
        self.tokens = min(max_rps, self.tokens + (now - self.last_t) * max_rps)
        self.last_t = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


_policy = GatewayPolicy()
_limiter = _TokenBucket()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _auth_client, _compute_client
    _auth_client = DownstreamClient(
        service_name=SERVICE_NAME,
        max_connections=MAX_CONCURRENT * 2,
        timeout_ms=AUTH_TIMEOUT_MS,
        max_retries=DOWNSTREAM_RETRIES,
    )
    _compute_client = DownstreamClient(
        service_name=SERVICE_NAME,
        max_connections=MAX_CONCURRENT * 2,
        timeout_ms=COMPUTE_TIMEOUT_MS,
        max_retries=DOWNSTREAM_RETRIES,
    )
    try:
        yield
    finally:
        if _auth_client is not None:
            await _auth_client.close()
        if _compute_client is not None:
            await _compute_client.close()


app = FastAPI(title="NEXUS Gateway", version="0.1.0", lifespan=lifespan)
install_trace_middleware(app, SERVICE_NAME)


class WorkRequest(BaseModel):
    key: str
    payload: str
    client_id: str = "loadgen"
    work_units: int = 1


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "inflight": _pool.metrics.inflight,
        "rejected_total": _pool.metrics.rejected_total,
        "policy": _policy.model_dump(),
    }


@app.get("/_policy")
async def get_policy() -> dict:
    return _policy.model_dump()


@app.post("/_policy")
async def update_policy(new_policy: GatewayPolicy) -> dict:
    global _policy
    _policy = new_policy
    if _auth_client is not None:
        _auth_client.configure(timeout_ms=new_policy.auth_timeout_ms, max_retries=new_policy.retries)
    if _compute_client is not None:
        _compute_client.configure(
            timeout_ms=new_policy.compute_timeout_ms,
            max_retries=new_policy.retries,
        )
    return _policy.model_dump()


@app.post("/_policy/compute")
async def proxy_compute_policy(body: dict[str, Any]) -> dict:
    assert _compute_client is not None
    resp = await _compute_client.request("POST", f"{COMPUTE_URL}/_policy", peer_service="compute", json_body=body)
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


async def _verify_auth(token: str, client_id: str) -> None:
    assert _auth_client is not None
    try:
        resp = await _auth_client.request(
            "POST",
            f"{AUTH_URL}/verify",
            peer_service="auth",
            json_body={"token": token, "client_id": client_id},
        )
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="auth_timeout") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="auth_unreachable") from exc

    if resp.status_code == 401:
        raise HTTPException(status_code=401, detail="unauthorized")
    if resp.status_code >= 500:
        raise HTTPException(status_code=503, detail="auth_unavailable")


async def _call_compute(
    method: str,
    path: str,
    json_body: dict[str, Any] | None = None,
) -> dict:
    assert _compute_client is not None
    try:
        resp = await _compute_client.request(
            method,
            f"{COMPUTE_URL}{path}",
            peer_service="compute",
            json_body=json_body,
        )
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="compute_timeout") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="compute_unreachable") from exc

    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="key_not_found")
    if resp.status_code >= 500:
        raise HTTPException(status_code=resp.status_code, detail="compute_error")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


def _cache_put(key: str, value: str) -> None:
    _read_cache[key] = {"key": key, "value": value}
    _read_cache.move_to_end(key)
    while len(_read_cache) > _MAX_CACHE:
        _read_cache.popitem(last=False)


@app.post("/work")
async def work(
    req: WorkRequest,
    authorization: str = Header(default="Bearer nexus-token-default"),
) -> dict:
    if not _limiter.allow(_policy.max_rps):
        raise HTTPException(status_code=429, detail="gateway_rate_limited")
    if _policy.circuit_breaker_open:
        raise HTTPException(status_code=503, detail="circuit_breaker_open")

    trace_id, _ = current_trace_context()
    token = authorization.removeprefix("Bearer ").strip()
    try:
        async with _pool.acquire():
            await _verify_auth(token=token, client_id=req.client_id)
            data = await _call_compute(
                "POST",
                "/process",
                json_body={
                    "key": req.key,
                    "payload": req.payload,
                    "work_units": req.work_units,
                },
            )
            if "digest" in data:
                _cache_put(req.key, data["digest"])
            data["trace_id"] = trace_id
            return data
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="gateway_pool_saturated") from exc


@app.get("/read/{key}")
async def read_key(
    key: str,
    authorization: str = Header(default="Bearer nexus-token-default"),
) -> dict:
    if not _limiter.allow(_policy.max_rps):
        raise HTTPException(status_code=429, detail="gateway_rate_limited")

    trace_id, _ = current_trace_context()
    token = authorization.removeprefix("Bearer ").strip()
    try:
        async with _pool.acquire():
            await _verify_auth(token=token, client_id="reader")
            if _policy.circuit_breaker_open:
                if _policy.read_cache_fallback and key in _read_cache:
                    cached = dict(_read_cache[key])
                    cached["cached"] = True
                    cached["trace_id"] = trace_id
                    return cached
                raise HTTPException(status_code=503, detail="circuit_breaker_open")

            try:
                data = await _call_compute("GET", f"/query/{key}")
            except HTTPException as exc:
                if exc.status_code >= 500 and _policy.read_cache_fallback and key in _read_cache:
                    cached = dict(_read_cache[key])
                    cached["cached"] = True
                    cached["trace_id"] = trace_id
                    return cached
                raise

            if "value" in data:
                _cache_put(key, data["value"])
            data["trace_id"] = trace_id
            return data
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="gateway_pool_saturated") from exc
