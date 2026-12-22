#!/bin/bash
# Install immutable inputs before adding repositories to the runner group.
set -euo pipefail
[[ $EUID == 0 ]]
base=/opt/omnibci-ci
cfg=$(dirname "$(realpath "$0")")/../config/environments.toml
if [[ ${1:-} != --check ]]; then
    images=$(realpath "${1:?SIF directory}")
    ch=$(realpath "${2:?CH585F ch585 directory}")
    install -d -m 0755 "$base"/{images,wch-libraries}
fi

provision() {
    local src=$1 dst=$2 sha=$3 tmp
    if [[ ! -e $dst && ! -L $dst && -n $src ]]; then
        tmp=$(mktemp "$dst.XXXXXXXX")
        install -m 0444 "$src" "$tmp"
        if ! echo "$sha  $tmp" | sha256sum -c -; then
            rm -f -- "$tmp"
            return 1
        fi
        ln -T "$tmp" "$dst"
        unlink "$tmp"
    fi
    [[ -f $dst && ! -L $dst && $(stat -c %u:%a "$dst") == 0:444 ]]
    echo "$sha  $dst" | sha256sum -c -
}

for env in arm-gnu-v14.2.1 wch-riscv-gcc-v12.2.0; do
    read -r file hash < <(python3 -I -c '
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    item = tomllib.load(f)["environments"][sys.argv[2]]
print(item["image"], item["sha256"])' "$cfg" "$env")
    provision "${images:+$images/$file}" "$base/images/$file" "$hash"
done
# BCIBand Get-WchLibraries.ps1 pins CH585F 2a21bc75a05844f17aaac622169d326435254974.
provision "${ch:+$ch/StdPeriphDriver/libISP585.a}" "$base/wch-libraries/libISP585.a" \
    8ede32a24e09344e86ecd74731069e19d6befa287bd6de2dd7c757c6f1d06a9e
provision "${ch:+$ch/LIB/libCH58xBLE.a}" "$base/wch-libraries/libCH58xBLE.a" \
    3e53f50dc0ad82282719e08c8fe5e67302876d369957723ce6dcd4a68c26ded6
