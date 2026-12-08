#!/usr/bin/env bash
set -euo pipefail

REPO_WSL="/mnt/c/Users/Ilakk/.gemini/antigravity/scratch/nexus"
mkdir -p "$REPO_WSL/logs"
LOG="$REPO_WSL/logs/m1_1_smoke.log"
: > "$LOG"

cd "$REPO_WSL"

cleanup() {
  echo "" | tee -a "$LOG"
  echo "[Cleanup] Stopping M1.1 Compose stack..." | tee -a "$LOG"
  sudo docker compose down --remove-orphans 2>&1 | tee -a "$LOG" || true
}
trap cleanup EXIT

echo "=== NEXUS M1.1 Four-Service Testbed Build & Smoke Test ===" | tee -a "$LOG"
sudo -v
sudo systemctl is-active --quiet docker || sudo systemctl start docker

echo "" | tee -a "$LOG"
echo "[1/5] Validating docker-compose.yml..." | tee -a "$LOG"
sudo docker compose config --quiet && echo "compose_config_ok" | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[2/5] Building and starting 4-service stack..." | tee -a "$LOG"
sudo docker compose up -d --build --wait 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[3/5] Container status and resource usage:" | tee -a "$LOG"
sudo docker compose ps 2>&1 | tee -a "$LOG"
sudo docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}" nexus-gateway nexus-auth nexus-compute nexus-storage 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[4/5] Running end-to-end API, trace propagation, and error-path tests..." | tee -a "$LOG"
python3 - << 'PYEOF' 2>&1 | tee -a "$LOG"
import concurrent.futures
import json
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8080"
AUTH = {"Authorization": "Bearer nexus-token-smoke", "Content-Type": "application/json"}

def req(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, json.loads(e.read().decode())

# 1. Gateway health
st, _, body = req("GET", "/health")
assert st == 200 and body["status"] == "ok", (st, body)
print("PASS health:", body)

# 2. Full 4-service write path: gateway -> auth -> compute -> storage
st, hdrs, body = req("POST", "/work", {"key": "k1", "payload": "hello-nexus", "work_units": 2}, AUTH)
assert st == 200 and body["status"] == "processed" and body["key"] == "k1", (st, body)
trace_id = body["trace_id"]
assert trace_id and hdrs.get("x-trace-id") == trace_id, (trace_id, hdrs)
print("PASS POST /work:", body)

# 3. Read path: gateway -> auth -> compute -> storage
st, _, body = req("GET", "/read/k1", headers={"Authorization": "Bearer nexus-token-smoke"})
assert st == 200 and body["key"] == "k1" and body["value"], (st, body)
print("PASS GET /read/k1:", body)

# 4. Auth rejection (401)
st, _, body = req("POST", "/work", {"key": "k2", "payload": "bad"}, {"Authorization": "Bearer invalid", "Content-Type": "application/json"})
assert st == 401, (st, body)
print("PASS invalid token -> 401:", body)

# 5. Missing key (404)
st, _, body = req("GET", "/read/does_not_exist", headers={"Authorization": "Bearer nexus-token-smoke"})
assert st == 404, (st, body)
print("PASS missing key -> 404:", body)

# 6. Small concurrent burst (20 requests)
t0 = time.perf_counter()
def burst_one(i):
    s, _, b = req("POST", "/work", {"key": f"burst-{i}", "payload": f"p-{i}", "work_units": 1}, AUTH)
    assert s == 200, (i, s, b)
    return s

with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
    results = list(ex.map(burst_one, range(20)))
dt = (time.perf_counter() - t0) * 1000
print(f"PASS 20 concurrent requests: all {len(results)} returned 200 in {dt:.1f} ms")
PYEOF

echo "" | tee -a "$LOG"
echo "[5/5] Sample structured trace spans across services (latest 12 lines):" | tee -a "$LOG"
sudo docker compose logs --no-color --tail=3 gateway auth compute storage 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "=== M1.1 Smoke Test PASSED ===" | tee -a "$LOG"
sleep 2
