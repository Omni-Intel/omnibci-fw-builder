#!/bin/bash
# Shared by CI and Release so a tag can cover the branch checks.
set -euo pipefail
ruff check .
ruff format --check .
python3 -B -m unittest discover -s .github/scripts -v
python3 -B -m unittest discover -s tests -v
for script in deploy/apply.sh deploy/hooks/*.sh; do
    bash -n "$script"
done
systemd-analyze verify deploy/systemd/*

out=$(mktemp -d)
trap 'rm -rf -- "$out"' EXIT
python3 -B deploy/package_release.py --output-dir "$out" --tag "$1" --commit "$GITHUB_SHA"
(cd "$out" && sha256sum -c SHA256SUMS)
tar -xzf "$out/omnibci-fw-builder-$1.tar.gz" -C "$out"
(
    cd "$out/omnibci-fw-builder-$1"
    test "v$(cat VERSION)" = "$1"
    test "$(cat REVISION)" = "$GITHUB_SHA"
    python3 -B -m unittest discover -s tests -v
)
if [[ -n "${2:-}" ]]; then
    mkdir -p "$2"
    cp "$out/omnibci-fw-builder-$1.tar.gz" "$out/SHA256SUMS" "$2/"
fi
