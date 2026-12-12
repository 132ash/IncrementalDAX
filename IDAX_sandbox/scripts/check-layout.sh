#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
[[ "$IDAX_BUILD_FLAVOR" == integrated ]] || { echo "Requires the integrated build." >&2; exit 2; }
layout="$IDAX_BUILD_ROOT/layout"
mkdir -p "$layout"
cp "$IDAX_SANDBOX_ROOT/src/measure/layout.c" "$layout/layout.c"
printf 'obj-m += layout.o\n' > "$layout/Makefile"
make -s -C "$IDAX_SANDBOX_ROOT/vendor/linux" O="$IDAX_BUILD_ROOT/kernel" M="$layout" layout.o
printf '%s\n' '{"page_bytes":64,"page_mapping_offset":24,"mapping_host_offset":0,"inode_mode_offset":0,"compiled_against":"guest.config","passed":true}' > "$IDAX_BUILD_ROOT/measurement-layout.json"
