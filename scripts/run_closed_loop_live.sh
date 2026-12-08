#!/usr/bin/env bash
set -euo pipefail

REPO_WSL="/mnt/c/Users/Ilakk/.gemini/antigravity/scratch/nexus"
VENV_PY="/home/ilakk/.venvs/nexus/bin/python"
mkdir -p "$REPO_WSL/logs"
LOG="$REPO_WSL/logs/closed_loop_live.log"
: > "$LOG"

cd "$REPO_WSL"

cleanup() {
  echo "" | tee -a "$LOG"
  echo "[Cleanup] Stopping live closed-loop Docker Compose stack..." | tee -a "$LOG"
  sudo docker compose down --remove-orphans 2>&1 | tee -a "$LOG" || true
}
trap cleanup EXIT

echo "=== NEXUS Stage 6 Live Closed-Loop Validation ===" | tee -a "$LOG"
sudo -v
sudo systemctl is-active --quiet docker || sudo systemctl start docker

echo "[1/2] Starting 4-service stack with /_policy endpoints..." | tee -a "$LOG"
sudo docker compose up -d --wait 2>&1 | tee -a "$LOG"

echo "[2/2] Running live closed-loop validation (benign_spike, net_delay B0 vs NEXUS, net_loss, cpu_throttle)..." | tee -a "$LOG"
sudo "$VENV_PY" -m eval.run_closed_loop_live --out-dir data/closed_loop_live 2>&1 | tee -a "$LOG"

echo "=== NEXUS Live Closed-Loop Validation Finished ===" | tee -a "$LOG"
sleep 2
