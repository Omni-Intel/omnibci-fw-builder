#!/bin/bash
# Install a trusted source bundle. This never starts or replaces live runners.
set -euo pipefail
umask 022
[[ $EUID == 0 ]] || { echo "Run as root" >&2; exit 1; }
image=$(realpath "${1:?Supply the ESP-IDF SIF}")
expected=${2:?Supply its trusted SHA-256}
deps=$(realpath "${3:?Supply a directory containing lib/ and actions/}")
cd "$(dirname "$0")/.."
base=/opt/omnibci-fw-builder/pool
images=/opt/omnibci-ci/images
sif=esp-idf_v6.1.1.sif
[[ -r $images/ncs_v3.4.1.sif && -r /opt/omnibci-ci/hal_stm32/.git/HEAD ]] ||
    { echo "Run prepare-ncs.sh before installing" >&2; exit 1; }
[[ $(basename "$image") == "$sif" && $expected =~ ^[a-f0-9]{64}$ ]]
[[ -f REVISION && $(<REVISION) =~ ^[a-f0-9]{40}$ ]] || { echo "Missing source bundle REVISION" >&2; exit 1; }
[[ -d $deps/lib && -d $deps/actions ]]
if systemctl list-units --no-legend --plain --state=active,activating,deactivating \
    'omnibci-fw-pool@*.service' 'omnibci-fw-archive@*.service' | grep -q .; then
    echo "Stop all pool instances and wait for pending archives" >&2
    exit 1
fi
for unit in omnibci-fw-archive.socket; do
    if [[ $(systemctl show "$unit" -p ActiveState --value) != @(inactive|failed) ]]; then
        echo "Stop $unit before updating" >&2
        exit 1
    fi
done
bash deploy/prepare-cross.sh --check
bash deploy/account.sh
bash deploy/development-keys.sh --check
install -d -m 0755 "$base" "$images"
stage=$(mktemp -d "$base/.install-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
mkdir -m 0755 "$stage"/{app,app/fw_builder,app/config,app/deploy,actions,lib}
install -m 0755 fw-builder "$stage/app/"
install -m 0644 REVISION "$stage/app/"
install -m 0644 fw_builder/*.py "$stage/app/fw_builder/"
install -m 0644 config/*.toml "$stage/app/config/"
install -d -m 0755 /opt/omnibci-ci/trust
install -m 0444 config/development.toml /opt/omnibci-ci/trust/development.toml
install -m 0755 deploy/{guard,cleanup,register}.sh "$stage/app/deploy/"
install -m 0644 deploy/runner.path deploy/retention.py "$stage/app/deploy/"
install -m 0644 deploy/omnibci-fw-retention.{service,timer} "$stage/app/deploy/"
# Copy regular data only. Recreate the ICU SONAMEs without following links.
for file in "$deps"/lib/{libicu*.so.*,icudt*l.dat}; do
    [[ -f $file && ! -L $file ]] || continue
    name=$(basename "$file")
    install -m 0644 "$file" "$stage/lib/$name"
    if [[ $name =~ ^(libicu[a-z0-9]+\.so\.[0-9]+)\.[0-9]+$ ]]; then
        ln -s "$name" "$stage/lib/${BASH_REMATCH[1]}"
    fi
done
for action in checkout upload-artifact; do
    dest="actions_$action"
    for file in "$deps/actions/$dest"/*.tar.gz; do
        [[ -f $file && ! -L $file ]] || continue
        name=$(basename "$file")
        [[ $name =~ ^[a-f0-9]{40}\.tar\.gz$ ]]
        [[ $(gzip -dc "$file" | git get-tar-commit-id) == "${name%.tar.gz}" ]]
        install -Dm 0644 "$file" "$stage/actions/$dest/$name"
    done
done
cp --reflink=auto "$image" "$stage/$sif"
chmod 0444 "$stage/$sif"
echo "$expected  $stage/$sif" | sha256sum -c -
mv -fT "$stage/$sif" "$images/$sif"
for part in app lib actions; do
    if [[ -e $base/$part ]]; then mv -T "$base/$part" "$stage/old-$part"; fi
    mv -T "$stage/$part" "$base/$part"
done
install -m 0644 deploy/omnibci-fw-{pool@.service,archive.socket,archive@.service} /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify omnibci-fw-pool@tr-fw-01.service omnibci-fw-archive.socket
runuser -u github-runner -- "$base/app/fw-builder" doctor
