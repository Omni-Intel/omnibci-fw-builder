#!/bin/bash
# Run asynchronously so NetworkManager never waits for network-online.target.
case "$2" in
    up|down|dhcp4-change|vpn-up|vpn-down|reapply|connectivity-change)
        unit=omnibci-fw-network.service
        if systemctl is-enabled --quiet "$unit" && systemctl is-active --quiet "$unit"; then
            systemctl --no-block reload "$unit"
        fi
        ;;
esac
