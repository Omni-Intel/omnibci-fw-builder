#!/bin/bash
# Run as root. Only the unprivileged subprocess unpacks and executes the runner.
set -euo pipefail
umask 077
slot=${1:?Usage: register.sh SLOT RUNNER_ARCHIVE SHA256 [--replace]}
archive=$(realpath "${2:?Runner archive required}")
expected=${3:?Runner checksum required}
[[ $EUID == 0 && $expected =~ ^[0-9a-f]{64}$ ]]
[[ $slot =~ ^tr-fw-[0-9]{2}$ ]]
[[ $# == 3 || ( $# == 4 && $4 == --replace ) ]]
base=/opt/omnibci-fw-builder/pool
instance=/var/lib/github-runner/runners/$slot
test -x "$base/app/fw-builder"
if systemctl is-active --quiet "omnibci-fw-pool@$slot.service"; then
    echo "Stop the runner before registering" >&2
    exit 1
fi
as_runner=(runuser -u github-runner -- env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8
    HOME="$instance/home" LD_LIBRARY_PATH="$base/lib" ICU_DATA="$base/lib")
# Verify the exact copy being extracted. Never execute config.sh as root.
"${as_runner[@]}" bash -ec '
    cd "$1"
    test ! -e runner || { echo "Runner directory exists" >&2; exit 1; }
    tmp=$(mktemp)
    trap "rm -f -- $tmp" EXIT
    cat >"$tmp"
    echo "$2  $tmp" | sha256sum -c -
    mkdir runner
    tar xzf "$tmp" -C runner
    cd runner
    install -m 700 bin/runsvc.sh runsvc.sh
    ./config.sh --version
' bash "$instance" "$expected" < "$archive"
# A short-lived registration token is read from stdin, never from argv.
exec "${as_runner[@]}" bash -ec '
    cd "$HOME/../runner"
    IFS= read -rs token
    export ACTIONS_RUNNER_INPUT_TOKEN="${token%$'"'"'\r'"'"'}"
    unset token
    test -n "$ACTIONS_RUNNER_INPUT_TOKEN"
    exec ./config.sh --unattended --url "https://github.com/Omni-Intel" \
        --name "$1" --runnergroup omnibci-firmware --no-default-labels \
        --labels omnibci-firmware,esp-idf-6-1-1,ncs-3-4-1,arm-gnu-14-2-1,wch-riscv-gcc-12-2-0 --work _work "${@:2}"
' bash "$slot" "${@:4}"
