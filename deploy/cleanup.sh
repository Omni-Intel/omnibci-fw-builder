#!/bin/bash
set -eu
cd /
exec "$OMNI_FW_ROOT/app/fw" cleanup
