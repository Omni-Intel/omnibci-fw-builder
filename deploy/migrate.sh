#!/bin/bash
# Run as the former service owner. Stop idle user services before copying.
set -euo pipefail
umask 077
old="$HOME/.local/share/omnibci-fw-builder"
root=/var/lib/github-runner
[[ $EUID -ne 0 && $(realpath "$old") == "$old" ]]
[[ $(id -un) != github-runner && -f $old/app/REVISION ]]
for unit in omnibci-fw@esp32.service omnibci-fw@esp32-v2.service omnibci-fw-retention.{timer,service}; do
    if systemctl --user is-active --quiet "$unit"; then
        echo "Stop $unit first" >&2
        exit 1
    fi
done
for project in esp32 esp32-v2; do
    cd "$old/$project"
    dirs=(archive)
    [[ ! -d failed ]] || dirs+=(failed)
    if [[ ${1:-} == --copy ]]; then
        [[ $# == 1 ]]
        if systemctl is-active --quiet "omnibci-fw@$project.service" ||
           systemctl is-active --quiet omnibci-fw-retention.timer ||
           systemctl is-active --quiet omnibci-fw-retention.service; then
            echo "Stop the destination runner and timer first" >&2
            exit 1
        fi
        # Never extract as root. Reuse cache entries without overwriting local runs.
        [[ -z $(find "${dirs[@]}" cache ! -type f ! -type d -print -quit) ]]
        tar cf - "${dirs[@]}" cache | sudo -n -u github-runner tar -C "$root/$project" \
            --no-same-owner --no-same-permissions --skip-old-files -xf -
    elif [[ ${1:-} != --verify || $# != 1 ]]; then
        echo "Usage: migrate.sh --copy|--verify" >&2
        exit 2
    fi
    find "${dirs[@]}" -type f -print0 | xargs -0 -r sha256sum |
        sudo -n -u github-runner bash -ec 'cd "$1"; sha256sum --quiet -c -' bash "$root/$project"
    echo "$project verified $(find archive -name manifest.json | wc -l) original bundles"
done
