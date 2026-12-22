#!/bin/bash
# Create a local, non-interactive service identity. Never adopt an unrelated account.
set -euo pipefail
[[ $EUID == 0 ]] || { echo "Run as root" >&2; exit 1; }
user=github-runner
root=/var/lib/github-runner
shell=$(command -v nologin)
if ! getent passwd "$user" >/dev/null; then
    if getent group "$user" >/dev/null || [[ -e $root || -L $root ]]; then
        echo "Existing group or state path. Check ownership before installing." >&2
        exit 1
    fi
    useradd --system --user-group --home-dir "$root" --no-create-home --shell "$shell" "$user"
    passwd -l "$user"
fi
[[ $(getent passwd "$user" | cut -d: -f6,7) == "$root:$shell" ]]
[[ $(id -Gn "$user") == "$user" && $(id -u "$user") -ne 0 && $(id -g "$user") -ne 0 ]]
passwd -S "$user" | grep -Eq '^github-runner L(K)? '
[[ ! -L $root ]]
# Keep the instance names and SSH configuration outside the writable directories.
install -d -o root -g "$user" -m 0750 "$root"
for parent in runners cache projects; do
    [[ ! -L $root/$parent ]]
    install -d -o root -g "$user" -m 0750 "$root/$parent"
done
ensure_private_dir() {
    local dir=$1
    if [[ ! -e $dir && ! -L $dir ]]; then
        install -d -o "$user" -g "$user" -m 0700 "$dir"
    fi
    [[ -d $dir && ! -L $dir && $(stat -c '%U:%G:%a' "$dir") == "$user:$user:700" ]]
}
for project in esp32 esp32-v2 stm32 stm32-wifi ch585f bciband; do
    ensure_private_dir "$root/projects/$project"
    runuser -u "$user" -- mkdir -p -m 0700 "$root/projects/$project"/archive
done
if [[ $# == 0 ]]; then set -- tr-fw-01 tr-fw-02; fi
for slot in "$@"; do
    [[ $slot =~ ^tr-fw-[0-9]{2}$ ]]
    ensure_private_dir "$root/runners/$slot"
    ensure_private_dir "$root/cache/$slot"
    runuser -u "$user" -- mkdir -p -m 0700 "$root/runners/$slot"/{home,jobs}
done
id "$user"
