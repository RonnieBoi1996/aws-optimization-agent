#!/bin/bash
# Synthetic load for the sandbox "lightly used" instances (M4 eval fixtures).
#
# A steady, light load with no spikes: one process busy ~15% of each second
# on one vCPU, i.e. ~7.5% of a 2-vCPU instance, around the clock.
# - Above the idle threshold (5% average), so the instance isn't "idle".
# - Peak stays near the average. Compute Optimizer sizes for PEAK CPU, so the
#   first version (100% of one core for 8 min/hour) peaked at ~50% and was
#   judged "Optimized"; a flat 7.5% should read as over-provisioned.
# Needs no network or packages.
set -euo pipefail

cat > /etc/systemd/system/sandbox-load.service <<'UNIT'
[Unit]
Description=Optimizer sandbox synthetic CPU load (steady ~15% of one core)

[Service]
# timeout stops sha256sum after 0.15 s (exit 124, expected); then rest 0.85 s.
ExecStart=/bin/bash -c 'while true; do timeout 0.15 sha256sum /dev/zero || true; sleep 0.85; done'
Restart=always
Nice=10

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now sandbox-load.service
