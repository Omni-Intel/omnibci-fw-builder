#!/bin/bash
# Administrator only. Stage all three fixed development keys before exposing any.
set -euo pipefail
umask 077
[[ $EUID == 0 && $# == 1 ]]
cd "$(dirname "$0")/.."
if [[ $1 != --check ]]; then [[ -d $1 && $1 == /* ]]; fi
base=/opt/omnibci-ci/keys
dest=$base/development
group=github-runner
getent group "$group" >/dev/null
[[ ! -L $base && ! -L $dest ]]
check_keys() {
    local dir=$1 part key actual expected
    [[ $(find "$dir" -mindepth 1 -maxdepth 1 -printf x) == xxx ]]
    for part in stm32 e73 dongle; do
        key=$dir/$part-signing.pem
        [[ -f $key && ! -L $key && $(stat -c '%U:%G:%a' "$key") == root:$group:440 ]]
        expected=$(python3 -IB -c 'import tomllib,sys; print(tomllib.load(open("config/development.toml","rb"))[sys.argv[1]])' "$part")
        actual=$(openssl pkey -passin pass: -in "$key" -pubout -outform DER | sha256sum)
        [[ ${actual%% *} == "$expected" ]] || { echo "Wrong development key for $part" >&2; exit 1; }
    done
}
if [[ $1 != --check && ! -e $dest ]]; then
    install -d -o root -g "$group" -m 0750 "$base"
    stage=$(mktemp -d "$base/.keys-XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    for part in stm32 e73 dongle; do
        key=$1/$part-signing.pem
        [[ -f $key && ! -L $key ]]
        install -o root -g "$group" -m 0440 "$key" "$stage/"
    done
    check_keys "$stage"
    chgrp "$group" "$stage"
    chmod 0750 "$stage"
    mv -T "$stage" "$dest"
    trap - EXIT
fi
for dir in "$base" "$dest"; do
    [[ -d $dir && $(stat -c '%U:%G:%a' "$dir") == root:$group:750 ]]
done
check_keys "$dest"
echo 'Verified three development public key fingerprints and permissions.'
