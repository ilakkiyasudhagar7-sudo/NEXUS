#!/usr/bin/env bash
set -euo pipefail

REPO_WSL="/mnt/c/Users/Ilakk/.gemini/antigravity/scratch/nexus"
VENV_PY="/home/ilakk/.venvs/nexus/bin/python"
mkdir -p "$REPO_WSL/logs"
LOG="$REPO_WSL/logs/m1_2_nofault_integration.log"
: > "$LOG"

cd "$REPO_WSL"

cleanup() {
  echo "" | tee -a "$LOG"
  echo "[Cleanup] Tearing down 4-service Compose stack..." | tee -a "$LOG"
  sudo docker compose down --remove-orphans 2>&1 | tee -a "$LOG" || true
  echo "[Cleanup] Remaining NEXUS containers:" | tee -a "$LOG"
  sudo docker ps -a --filter "name=nexus-" 2>&1 | tee -a "$LOG"
  echo "[Cleanup] Remaining NEXUS networks:" | tee -a "$LOG"
  sudo docker network ls --filter "name=nexus_" 2>&1 | tee -a "$LOG"
}
trap cleanup EXIT

echo "=== NEXUS Complete M1.0-M1.2 No-Fault Verification ===" | tee -a "$LOG"
sudo -v
sudo systemctl is-active --quiet docker || sudo systemctl start docker

echo "" | tee -a "$LOG"
echo "[1/7] Building & starting 4-service Compose stack (no faults)..." | tee -a "$LOG"
sudo docker compose up -d --build --wait 2>&1 | tee -a "$LOG"
sudo docker compose ps 2>&1 | tee -a "$LOG"
sudo docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}" \
  nexus-gateway nexus-auth nexus-compute nexus-storage 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[2/7] Verifying dual-bridge network isolation & zero host port exposure on internal services..." | tee -a "$LOG"
sudo "$VENV_PY" - << 'PYEOF' 2>&1 | tee -a "$LOG"
import json, subprocess

expected = {
    "nexus-gateway": {"edge": True, "core": True, "ports": True},
    "nexus-auth": {"edge": False, "core": True, "ports": False},
    "nexus-compute": {"edge": False, "core": True, "ports": False},
    "nexus-storage": {"edge": False, "core": True, "ports": False},
}
for cname, exp in expected.items():
    raw = subprocess.check_output(["docker", "inspect", cname], text=True)
    info = json.loads(raw)[0]
    nets = sorted(info["NetworkSettings"]["Networks"].keys())
    ports = info["NetworkSettings"]["Ports"] or {}
    has_edge = any("nexus_edge" in n for n in nets)
    has_core = any("nexus_core" in n for n in nets)
    has_host_port = any(v for v in ports.values())
    assert has_edge == exp["edge"], (cname, nets)
    assert has_core == exp["core"], (cname, nets)
    assert has_host_port == exp["ports"], (cname, ports)
    print(f"PASS isolation {cname:14s}: nets={nets} host_port_bound={has_host_port}")
PYEOF

echo "" | tee -a "$LOG"
echo "[3/7] Auditing FaultInjector PID / core-IP / egress-iface resolution (READ-ONLY)..." | tee -a "$LOG"
sudo "$VENV_PY" - << 'PYEOF' 2>&1 | tee -a "$LOG"
from fault_injector.injector import FaultInjector

inj = FaultInjector()
for svc in ("gateway", "auth", "compute", "storage"):
    pid = inj.resolve_container_pid(svc)
    ip = inj.resolve_container_core_ip(svc)
    print(f"service={svc:8s} pid={pid} core_ip={ip}")

for src, dst in (("gateway", "auth"), ("gateway", "compute"), ("compute", "storage")):
    src_pid = inj.resolve_container_pid(src)
    dst_ip = inj.resolve_container_core_ip(dst)
    iface = inj.resolve_egress_iface(src_pid, dst_ip)
    print(f"link={src}->{dst} src_pid={src_pid} dst_ip={dst_ip} egress_iface={iface}")
PYEOF

echo "" | tee -a "$LOG"
echo "[4/7] Verifying 4-service cross-hop trace propagation & parent_span_id linkage..." | tee -a "$LOG"
PROBE_TRACE="audittrace0000000000000000000001"
"$VENV_PY" - << PYEOF 2>&1 | tee -a "$LOG"
import json, urllib.request
req = urllib.request.Request(
    "http://127.0.0.1:8080/work",
    data=json.dumps({"key": "probe-key", "payload": "audit", "work_units": 1}).encode(),
    headers={
        "Authorization": "Bearer nexus-token-audit",
        "Content-Type": "application/json",
        "X-Trace-Id": "${PROBE_TRACE}",
    },
    method="POST",
)
with urllib.request.urlopen(req, timeout=5) as resp:
    body = json.loads(resp.read().decode())
    assert resp.status == 200 and body["trace_id"] == "${PROBE_TRACE}"
    print("Probe response:", body)
PYEOF
sleep 0.5
PROBE_LOGS="$(mktemp)"
sudo docker compose logs --no-color gateway auth compute storage > "$PROBE_LOGS"
"$VENV_PY" - "$PROBE_LOGS" << PYEOF 2>&1 | tee -a "$LOG"
import json, sys
from pathlib import Path
spans = {}
for line in Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    if '"event": "span"' not in line or "${PROBE_TRACE}" not in line:
        continue
    obj = json.loads(line.split("|", 1)[1].strip())
    spans[obj["service"]] = obj
    print("SPAN:", json.dumps(obj))

assert set(spans.keys()) == {"gateway", "auth", "compute", "storage"}, spans.keys()
assert spans["gateway"]["parent_span_id"] is None
assert spans["auth"]["parent_span_id"] == spans["gateway"]["span_id"]
assert spans["compute"]["parent_span_id"] == spans["gateway"]["span_id"]
assert spans["storage"]["parent_span_id"] == spans["compute"]["span_id"]
print("PASS 4-hop causal span linkage verified.")
PYEOF
rm -f "$PROBE_LOGS"

echo "" | tee -a "$LOG"
echo "[5/7] Running STEADY baseline (15 RPS, 10s, seed=42) and asserting zero errors..." | tee -a "$LOG"
"$VENV_PY" -m loadgen.cli --url http://127.0.0.1:8080 --config configs/baseline_steady.yaml --format table --out logs/audit_steady.jsonl 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[6/7] Running RAMP baseline (10->35 RPS, 10s, seed=42) and asserting zero errors..." | tee -a "$LOG"
"$VENV_PY" -m loadgen.cli --url http://127.0.0.1:8080 --config configs/baseline_ramp.yaml --format table --out logs/audit_ramp.jsonl 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[7/7] Running BENIGN_SPIKE baseline (10->45 RPS, 12s, seed=42) and asserting zero errors..." | tee -a "$LOG"
"$VENV_PY" -m loadgen.cli --url http://127.0.0.1:8080 --config configs/baseline_benign_spike.yaml --format table --out logs/audit_benign_spike.jsonl 2>&1 | tee -a "$LOG"

"$VENV_PY" - << 'PYEOF' 2>&1 | tee -a "$LOG"
import json
from pathlib import Path

for name in ("steady", "ramp", "benign_spike"):
    rows = [json.loads(ln) for ln in Path(f"logs/audit_{name}.jsonl").read_text().splitlines() if ln.strip()]
    bad = [r for r in rows if not (200 <= r["status_code"] < 300) or r["error"] is not None]
    assert rows and not bad, f"{name} had unexpected failures: {bad[:5]}"
    print(f"PASS zero-error verification for {name}: {len(rows)}/{len(rows)} HTTP 2xx")
PYEOF

echo "" | tee -a "$LOG"
echo "=== NEXUS Part A Audit PASSED ===" | tee -a "$LOG"
sleep 2
