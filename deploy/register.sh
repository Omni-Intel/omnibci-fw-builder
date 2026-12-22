#!/bin/bash
# Run as root. Only the unprivileged subprocess unpacks and executes the runner.
set -euo pipefail
umask 077
project=${1:?Usage: register.sh PROJECT RUNNER_ARCHIVE SHA256 [--replace]}
archive=$(realpath "${2:?Runner archive required}")
expected=${3:?Runner checksum required}
[[ $EUID == 0 && $expected =~ ^[0-9a-f]{64}$ ]]
[[ $project == esp32 || $project == esp32-v2 ]]
[[ $# == 3 || ( $# == 4 && $4 == --replace ) ]]
base=/opt/omnibci-fw-builder
instance=/var/lib/github-runner/$project
test -x "$base/app/fw"
if systemctl is-active --quiet "omnibci-fw@$project.service"; then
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
    exec ./config.sh --unattended --url "https://github.com/Omni-Intel/omnibci-fw-$1" \
        --name "tr-fw-$1" --no-default-labels --labels "omnibci-fw-$1" --work _work "${@:2}"
' bash "$project" "${@:4}"
