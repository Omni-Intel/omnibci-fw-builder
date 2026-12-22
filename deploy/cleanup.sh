#!/bin/bash
set -eu
cd /
exec "$FW_BUILDER_ROOT/app/fw-builder" cleanup
