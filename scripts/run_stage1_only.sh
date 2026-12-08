#!/usr/bin/env bash
set -euo pipefail

REPO_WSL="/mnt/c/Users/Ilakk/.gemini/antigravity/scratch/nexus"
VENV_PY="/home/ilakk/.venvs/nexus/bin/python"
mkdir -p "$REPO_WSL/logs"
LOG="$REPO_WSL/logs/stage1_benchmark.log"
: > "$LOG"

cd "$REPO_WSL"

cleanup() {
  echo "" | tee -a "$LOG"
  echo "[Cleanup] Stopping Stage 1 Docker Compose stack..." | tee -a "$LOG"
  sudo docker compose down --remove-orphans 2>&1 | tee -a "$LOG" || true
}
trap cleanup EXIT

echo "=== NEXUS Stage 1 Live Fault Benchmark ===" | tee -a "$LOG"
sudo -v
sudo systemctl is-active --quiet docker || sudo systemctl start docker

echo "[1/2] Starting 4-service stack..." | tee -a "$LOG"
sudo docker compose up -d --wait 2>&1 | tee -a "$LOG"

echo "[2/2] Running Stage 1 live experiments (6 fault classes + benign_spike control)..." | tee -a "$LOG"
sudo "$VENV_PY" -m eval.run_stage1 --suite quick --out-dir data/stage1_runs --recreate-between-runs 2>&1 | tee -a "$LOG"

echo "=== Stage 1 Live Benchmark Finished ===" | tee -a "$LOG"
sleep 2
