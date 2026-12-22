#!/bin/bash
# Copy only historical data. Keep both repository runners available for rollback.
set -euo pipefail
root=/var/lib/github-runner
[[ $EUID == 0 && $# == 1 ]]
case "$1" in
    --copy|--verify) ;;
    *) echo "Usage: migrate.sh --copy|--verify" >&2; exit 2 ;;
esac
if [[ $1 == --copy ]]; then
    for unit in omnibci-fw@esp32.service omnibci-fw@esp32-v2.service omnibci-fw-retention.{timer,service}; do
        [[ $(systemctl show "$unit" -p ActiveState --value) == @(inactive|failed) ]] ||
            { echo "Stop $unit before migration" >&2; exit 1; }
    done
fi
cd "$root"
for project in esp32 esp32-v2; do
    # No credentials, worktrees or old shared caches cross into the pool.
    runuser -u github-runner -- bash -euo pipefail -c '
        cd "$1"
        target="../projects/$1"
        [[ -d archive && -d $target/archive ]]
        for folder in archive failed; do
            [[ -d $folder ]] || continue
            [[ ! -L $folder && ! -L $target/$folder ]]
            [[ -z $(find "$folder" ! -type d ! -type f -print -quit) ]]
            if [[ $2 == --copy ]]; then
                rsync -rt --ignore-existing "$folder/" "$target/$folder/"
            fi
            if [[ -n $(find "$folder" -type f -print -quit) ]]; then
                find "$folder" -type f -print0 | xargs -0 sha256sum |
                    (cd "$target"; sha256sum -c --quiet -)
            fi
        done
        echo "$1 verified $(find archive -name manifest.json | wc -l) original bundles"
    ' bash "$project" "$1"
done
