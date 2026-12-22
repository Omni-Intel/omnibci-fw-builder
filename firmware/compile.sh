#!/bin/bash
# Executed inside the isolated ESP-IDF image. No Git credentials or hardware.
set -euo pipefail
board=$1
version=$2

cmake -S tests -B /build/tests -G Ninja
cmake --build /build/tests --parallel 8
ctest --test-dir /build/tests --no-tests=error --output-on-failure
python -B -m unittest discover -s tests -p 'test_*.py'

case "$board" in
    legacy|v1)
        entry=build.py
        # Older firmware revisions kept the build entry point under tools/.
        if [[ ! -f "$entry" && -f tools/build.py ]]; then
            entry=tools/build.py
        fi
        python -B "$entry" --board "$board" --build-root /build
        ;;
    v2)
        idf.py -B /build/v2 -D IDF_TARGET=esp32c3 -D SDKCONFIG=/build/v2/sdkconfig \
            -D PROJECT_VER="$version" build merge-bin -o factory.bin
        ;;
    *)
        exit 2
        ;;
esac
