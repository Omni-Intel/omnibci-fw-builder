#!/bin/bash
# Optional IPv4 HTTPS policy for the dedicated Actions account.
set -euo pipefail
export LC_ALL=C
unit=omnibci-fw-network.service
if [[ ${1:-} == install ]]; then
    here=$(dirname "$(realpath "$0")")
    install -Dm0755 "$here/network.sh" /usr/local/libexec/omnibci-fw-network
    install -Dm0644 "$here/../systemd/$unit" "/etc/systemd/system/$unit"
    install -Dm0755 "$here/90-omnibci-fw-network.sh" /etc/NetworkManager/dispatcher.d/90-omnibci-fw-network
    install -d /etc/systemd/system/omnibci-fw-pool@.service.d
    printf '[Unit]\nAfter=%s\n' "$unit" > /etc/systemd/system/omnibci-fw-pool@.service.d/50-network.conf
    systemctl daemon-reload
    systemctl enable "$unit"
    systemctl reload-or-restart "$unit"
    exit
fi

case ${1:-} in start|refresh|stop) ;; *) exit 2 ;; esac
uid=$(id -u github-runner)
[[ $uid -gt 0 ]]
match=(uidrange "$uid-$uid" ipproto tcp dport 443)
local_rule=(pref 30467 "${match[@]}" lookup main suppress_prefixlength 0)
external_rule=(pref 30468 "${match[@]}" lookup 48468)
local_now=$(ip -4 rule show pref 30467 | xargs)
external_now=$(ip -4 rule show pref 30468 | xargs)
route=$(ip -4 route show table 48468 2>/dev/null || true)
if [[ $1 == start && -n $local_now$external_now$route ]]; then
    echo "Policy priorities or table already occupied" >&2
    exit 1
fi
# Never remove unrelated routing entries, including on a later reload.
[[ ! $local_now || $local_now == "30467: from all ${local_rule[*]:2}" ]]
[[ ! $external_now || $external_now == "30468: from all ${external_rule[*]:2}" ]]
[[ ! $route || $route =~ ^default\ via\ [0-9.]+\ dev\ [^[:space:]]+\ mtu\ 1240\ advmss\ 1200([[:blank:]]+linkdown)?[[:blank:]]*$ ]]

remove_policy() {
    if [[ $external_now ]]; then ip -4 rule del "${external_rule[@]}"; fi
    if [[ $local_now ]]; then ip -4 rule del "${local_rule[@]}"; fi
    if [[ $route ]]; then ip -4 route del default table 48468; fi
}

if [[ $1 == stop ]]; then
    remove_policy
    exit
fi
default=$(ip -4 route show table main default | sed -n '1p')
if [[ ! $default =~ ^default\ via\ ([0-9.]+)\ dev\ ([^[:space:]]+) || $default == *linkdown* ]]; then
    echo "No usable IPv4 default gateway. Leaving normal routing in place."
    remove_policy
    exit
fi
gateway=${BASH_REMATCH[1]}
device=${BASH_REMATCH[2]}
apply_or_rollback() {
    if ! ip -4 "$@"; then
        remove_policy
        exit 1
    fi
}
apply_or_rollback route replace default via "$gateway" dev "$device" mtu 1240 advmss 1200 table 48468
route=installed
if [[ ! $local_now ]]; then
    apply_or_rollback rule add "${local_rule[@]}"
    local_now=installed
fi
if [[ ! $external_now ]]; then
    apply_or_rollback rule add "${external_rule[@]}"
fi
echo "Runner uid $uid IPv4 HTTPS via $gateway dev $device MTU 1240 MSS 1200"
