#!/bin/bash
# Executed inside the isolated ESP-IDF image. No Git credentials or hardware.
set -euo pipefail
board=$1

cmake -S tests -B /build/tests -G Ninja
cmake --build /build/tests --parallel 8
ctest --test-dir /build/tests --no-tests=error --output-on-failure
python -B -m unittest discover -s tests -p 'test_*.py'

case "$board" in
    legacy|v1|v2) ;;
    *) exit 2 ;;
esac

entry=build.py
if [[ "$board" != v2 && ! -f "$entry" && -f tools/build.py ]]; then
    entry=tools/build.py
fi
python -B "$entry" --board "$board" --build-root /build
