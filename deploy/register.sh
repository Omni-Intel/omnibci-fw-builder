#!/bin/bash
# Read one repository-scoped, short-lived registration token from stdin.
set -euo pipefail
umask 077
project=${1:?Usage: register.sh PROJECT RUNNER_ARCHIVE SHA256}
archive=$(realpath "${2:?Runner archive required}")
expected=${3:?Runner checksum required}
case "$project" in
    esp32|esp32-v2) ;;
    *) echo "Unknown project" >&2; exit 2 ;;
esac
base="$HOME/.local/share/omnibci-fw-builder"
instance="$base/$project"
test -x "$base/app/fw"
test ! -e "$instance/runner" || { echo "Runner directory already exists" >&2; exit 1; }
[[ "$expected" =~ ^[0-9a-f]{64}$ ]]
echo "$expected  $archive" | sha256sum -c -
mkdir -p "$instance"/{runner,home,archive,cache}
cd "$instance/runner"
tar xzf "$archive"
install -m 700 bin/runsvc.sh runsvc.sh
export HOME="$instance/home" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8
export LD_LIBRARY_PATH="$base/lib" ICU_DATA="$base/lib"
./config.sh --version
IFS= read -rs token
export ACTIONS_RUNNER_INPUT_TOKEN="${token%$'\r'}"
unset token
test -n "$ACTIONS_RUNNER_INPUT_TOKEN"
./config.sh --unattended --url "https://github.com/Omni-Intel/omnibci-fw-$project" \
    --name "tr-fw-$project" --no-default-labels --labels "omnibci-fw-$project" --work _work
