#!/bin/bash
# Install the reviewed commit locally. Runner registration is a separate step.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
base="$HOME/.local/share/omnibci-fw-builder"
unit="$HOME/.config/systemd/user"
mkdir -p "$base/lib" "$unit"
stage=$(mktemp -d "$base/install-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
commit=$(git rev-parse --verify HEAD)
git archive "$commit" fw firmware deploy | tar -xC "$stage"
echo "$commit" >"$stage/REVISION"
"$stage/fw" list
if [[ -e "$base/app" ]]; then
    echo "Stop the runners and move $base/app aside before upgrading." >&2
    exit 1
fi
mv "$stage" "$base/app"
install -m 600 "$base/app/deploy/omnibci-fw@.service" "$unit/"
systemctl --user daemon-reload
