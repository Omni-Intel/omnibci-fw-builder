#!/bin/bash
# Separate cutover so the original timer can remain in use during staging.
set -euo pipefail
[[ $EUID == 0 ]]
base=/opt/omnibci-fw-builder/pool/app
root=/var/lib/github-runner/projects
for unit in omnibci-fw-retention.{timer,service} omnibci-fw@esp32{,-v2}.service; do
    [[ $(systemctl show "$unit" -p ActiveState --value) == @(inactive|failed) ]] ||
        { echo "Stop $unit first" >&2; exit 1; }
done
cd /
runuser -u github-runner -- env FW_BUILDER_ARCHIVES="$root" python3 -IB "$base/deploy/retention.py"
install -m 0644 "$base"/deploy/omnibci-fw-retention.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify omnibci-fw-retention.timer omnibci-fw-retention.service
systemctl enable --now omnibci-fw-retention.timer
