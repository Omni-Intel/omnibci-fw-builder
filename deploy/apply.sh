#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo "Run as root" >&2; exit 1; }
exec /usr/bin/python3 -IB "$(dirname "$0")/admin.py" apply "$@"
