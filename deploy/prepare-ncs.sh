#!/bin/bash
# Prepare read-only NCS inputs before enabling the runner label. Run as an
# administrator with sudo access, never from an Actions job.
set -euo pipefail
umask 022
image=$(realpath "${1:?Supply ncs_v3.4.1.sif}")
expected=${2:?Supply the trusted SIF SHA-256}
source_hal=$(realpath "${3:?Supply a trusted local hal_stm32 Git checkout}")
pin=c9550199186236d610092f4005f8c9bae2a6bfcf
base=/opt/omnibci-ci
dest=$base/images/ncs_v3.4.1.sif
hal=$base/hal_stm32
[[ $EUID != 0 && $expected =~ ^[0-9a-f]{64}$ ]]
[[ $(basename "$image") == ncs_v3.4.1.sif ]]
sudo install -d -m 0755 "$base/images"
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
if [[ ! -e $hal ]]; then
    git init -q "$stage/hal"
    git -C "$stage/hal" fetch -q --no-tags --depth=1 "$source_hal" "$pin"
    git -C "$stage/hal" checkout -q --detach "$pin"
    [[ -z $(find "$stage/hal" -type l -print -quit) ]]
    # Keep a standalone Git database for the firmware's revision checks.
    tmp=$(sudo mktemp -d "$base/.hal-XXXXXXXX")
    sudo cp -R --no-preserve=ownership "$stage/hal/." "$tmp/"
    sudo chmod -R a+rX,go-w "$tmp"
    sudo mv -T "$tmp" "$hal"
fi
git_hal() { git -c safe.directory="$hal" --no-optional-locks -C "$hal" "$@"; }
[[ $(git_hal rev-parse HEAD) == "$pin" && -z $(git_hal status --porcelain) ]]
if [[ ! -e $dest ]]; then
    tmp=$(sudo mktemp "$base/images/.ncs-XXXXXXXX")
    sudo cp --reflink=auto "$image" "$tmp"
    if ! echo "$expected  $tmp" | sudo sha256sum -c -; then
        sudo rm -- "$tmp"
        exit 1
    fi
    sudo chmod 0444 "$tmp"
    sudo mv -T "$tmp" "$dest"
fi
[[ ! -L $hal && ! -L $dest && $(stat -c '%U:%a' "$dest") == root:444 ]]
[[ -z $(find "$hal" \( ! -user root -o -perm /022 -o -type l \) -print -quit) ]]
echo "$expected  $dest" | sha256sum -c -
echo "STM32 HAL $pin"
if [[ $# == 4 ]]; then
    sudo bash "$(dirname "$0")/development-keys.sh" "$(realpath "$4")"
fi
