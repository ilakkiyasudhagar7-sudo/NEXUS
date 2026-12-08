#!/usr/bin/env bash
set -euo pipefail

REPO_WSL="/mnt/c/Users/Ilakk/.gemini/antigravity/scratch/nexus"
mkdir -p "$REPO_WSL/logs"
LOG="$REPO_WSL/logs/m1_verify.log"
: > "$LOG"

cleanup() {
  echo "" | tee -a "$LOG"
  echo "[Cleanup] Removing temporary test containers and network..." | tee -a "$LOG"
  sudo docker rm -f nexus_smoke_a nexus_smoke_b >/dev/null 2>&1 || true
  sudo docker network rm nexus_smoke_net >/dev/null 2>&1 || true
  echo "[Cleanup] Remaining smoke containers/networks:" | tee -a "$LOG"
  sudo docker ps -a --filter "name=nexus_smoke" | tee -a "$LOG"
  sudo docker network ls --filter "name=nexus_smoke" | tee -a "$LOG"
}
trap cleanup EXIT

echo "=== NEXUS WSL2 Verification Suite ===" | tee -a "$LOG"
sudo -v

echo "" | tee -a "$LOG"
echo "[1/6] Disabling Docker auto-start at WSL boot (keeping running now)..." | tee -a "$LOG"
sudo systemctl disable docker.service docker.socket 2>&1 | tee -a "$LOG"
systemctl is-enabled docker.service docker.socket 2>&1 | tee -a "$LOG" || true
systemctl is-active docker.service 2>&1 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[2/6] Checking Docker Engine, Compose, iptables, and ground_truth dir..." | tee -a "$LOG"
sudo docker info --format 'ServerVersion={{.ServerVersion}} Storage={{.Driver}} Cgroup={{.CgroupDriver}}' | tee -a "$LOG"
sudo docker compose version | tee -a "$LOG"
sudo iptables --version | tee -a "$LOG"
sudo ls -ld /var/lib/nexus/ground_truth | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[3/6] Creating isolated Docker bridge network & two Alpine containers..." | tee -a "$LOG"
sudo docker network create --subnet 172.29.0.0/24 nexus_smoke_net | tee -a "$LOG"
sudo docker run -d --name nexus_smoke_a --network nexus_smoke_net alpine:3.20 sleep 120 | tee -a "$LOG"
sudo docker run -d --name nexus_smoke_b --network nexus_smoke_net alpine:3.20 sleep 120 | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[4/6] Baseline bridge ping (expect ~0.1-1.0 ms RTT)..." | tee -a "$LOG"
sudo docker exec nexus_smoke_a ping -c 5 -i 0.2 nexus_smoke_b | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[5/6] Resolving host veth for nexus_smoke_a and injecting +100ms tc netem delay..." | tee -a "$LOG"
IFINDEX=$(sudo docker exec nexus_smoke_a cat /sys/class/net/eth0/iflink | tr -d '\r')
VETH=$(ip -o link | awk -F': ' -v idx="$IFINDEX" '$1 == idx {print $2}' | cut -d@ -f1)
echo "Resolved container eth0 iflink=$IFINDEX -> host interface=$VETH" | tee -a "$LOG"
sudo tc qdisc replace dev "$VETH" root netem delay 100ms
sudo tc qdisc show dev "$VETH" | tee -a "$LOG"
sudo docker exec nexus_smoke_a ping -c 5 -i 0.2 nexus_smoke_b | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "[6/6] Removing tc netem qdisc and verifying recovery..." | tee -a "$LOG"
sudo tc qdisc del dev "$VETH" root
sudo tc qdisc show dev "$VETH" | tee -a "$LOG"
sudo docker exec nexus_smoke_a ping -c 5 -i 0.2 nexus_smoke_b | tee -a "$LOG"

echo "" | tee -a "$LOG"
echo "=== Verification complete ===" | tee -a "$LOG"
sleep 2
