#!/bin/bash
# NetBird daemon first (state kept in /data), then the agent. The agent decides
# when to connect: only after the owner accepted the support agreement.
set -euo pipefail
mkdir -p /data/netbird/lib /data/netbird/etc
rm -rf /var/lib/netbird /etc/netbird
ln -s /data/netbird/lib /var/lib/netbird
ln -s /data/netbird/etc /etc/netbird

netbird service run --log-file console --log-level warn &
for _ in $(seq 30); do [ -S /var/run/netbird.sock ] && break; sleep 1; done

exec python3 -u /opt/agent/agent.py
