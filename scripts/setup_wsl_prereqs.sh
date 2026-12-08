#!/usr/bin/env bash
set -euo pipefail

LOG="/tmp/nexus_m1_install.log"
: > "$LOG"

echo "=== NEXUS WSL2 Prerequisites Setup ===" | tee -a "$LOG"
echo "Manual Docker start only; ilakk NOT added to docker group." | tee -a "$LOG"
echo ""
sudo -v

echo "" | tee -a "$LOG"
echo "[Step 1/5] sudo apt-get update" | tee -a "$LOG"
sudo apt-get update 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[Step 2/5] sudo apt-get install -y docker.io docker-compose-v2 iptables" | tee -a "$LOG"
sudo apt-get install -y docker.io docker-compose-v2 iptables 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[Step 3/5] sudo systemctl start docker" | tee -a "$LOG"
sudo systemctl start docker 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[Step 4/5] sudo modprobe sch_netem sch_tbf" | tee -a "$LOG"
sudo modprobe sch_netem sch_tbf 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[Step 5/5] sudo mkdir -p /var/lib/nexus/ground_truth && sudo chmod 0700 /var/lib/nexus/ground_truth" | tee -a "$LOG"
sudo mkdir -p /var/lib/nexus/ground_truth 2>&1 | tee -a "$LOG"
sudo chmod 0700 /var/lib/nexus/ground_truth 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "=== Installation finished cleanly ===" | tee -a "$LOG"
sleep 2
