#!/usr/bin/env bash
set -euo pipefail

REPO_WSL="/mnt/c/Users/Ilakk/.gemini/antigravity/scratch/nexus"
VENV_PY="/home/ilakk/.venvs/nexus/bin/python"
GATEWAY_URL="${NEXUS_GATEWAY_URL:-http://127.0.0.1:8080}"

cd "$REPO_WSL"

usage() {
  cat << 'EOF'
NEXUS Developer CLI (Stage 1: Testbed & Workload Observation)

Usage:
  bash scripts/nexus.sh start                         Build/start 4-service stack (requires sudo)
  bash scripts/nexus.sh status                        Show container health, resources & /health
  bash scripts/nexus.sh workload [steady|ramp|benign_spike]  Run deterministic baseline workload
  bash scripts/nexus.sh test                          Run Ruff lint + pytest suite (no sudo)
  bash scripts/nexus.sh stop                          Stop & remove containers/networks (requires sudo)
EOF
}

cmd_start() {
  sudo -v
  sudo systemctl is-active --quiet docker || sudo systemctl start docker
  echo "[NEXUS] Starting 4-service testbed..."
  sudo docker compose up -d --build --wait
  cmd_status
}

cmd_status() {
  echo "=== NEXUS Service Health & Resource Usage ==="
  sudo docker compose ps
  echo ""
  sudo docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}" \
    nexus-gateway nexus-auth nexus-compute nexus-storage 2>/dev/null || true
  echo ""
  echo -n "Gateway /health: "
  "$VENV_PY" -c "import urllib.request; print(urllib.request.urlopen('${GATEWAY_URL}/health', timeout=2).read().decode())" \
    2>/dev/null || echo "UNREACHABLE (is NEXUS started?)"
}

cmd_workload() {
  local profile="${1:-steady}"
  local cfg="configs/baseline_${profile}.yaml"
  if [[ ! -f "$cfg" ]]; then
    echo "Unknown profile '$profile'. Choose: steady, ramp, benign_spike" >&2
    exit 1
  fi

  echo "[NEXUS] Checking gateway health at ${GATEWAY_URL}/health..."
  "$VENV_PY" -c "import urllib.request; print('Gateway:', urllib.request.urlopen('${GATEWAY_URL}/health', timeout=3).read().decode())"

  mkdir -p logs
  echo "[NEXUS] Running baseline workload '$profile' ($cfg)..."
  "$VENV_PY" -m loadgen.cli --url "$GATEWAY_URL" --config "$cfg" --format table --out "logs/last_${profile}.jsonl"
  echo ""
  echo -n "Post-workload gateway /health: "
  "$VENV_PY" -c "import urllib.request; print(urllib.request.urlopen('${GATEWAY_URL}/health', timeout=3).read().decode())"
  echo "Raw per-request log saved to logs/last_${profile}.jsonl"
}

cmd_test() {
  echo "[NEXUS] Running Ruff lint..."
  "$VENV_PY" -m ruff check .
  echo "[NEXUS] Running pytest suite..."
  "$VENV_PY" -m pytest -v tests/
}

cmd_stop() {
  sudo -v
  echo "[NEXUS] Stopping and cleaning up containers and networks..."
  sudo docker compose down --remove-orphans
  echo "Remaining NEXUS containers:"
  sudo docker ps -a --filter "name=nexus-"
  echo "Remaining NEXUS networks:"
  sudo docker network ls --filter "name=nexus_"
}

ACTION="${1:-help}"
case "$ACTION" in
  start) cmd_start ;;
  status) cmd_status ;;
  workload) cmd_workload "${2:-steady}" ;;
  test) cmd_test ;;
  stop) cmd_stop ;;
  *) usage; exit 1 ;;
esac
