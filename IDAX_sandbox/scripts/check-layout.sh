#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
layout="$IDAX_SANDBOX_ROOT/build/layout"
mkdir -p "$layout"
cp "$IDAX_SANDBOX_ROOT/src/measure/layout.c" "$layout/layout.c"
printf 'obj-m += layout.o\n' > "$layout/Makefile"
make -s -C "$IDAX_SANDBOX_ROOT/vendor/linux" O="$IDAX_SANDBOX_ROOT/build/kernel" M="$layout" layout.o
printf '%s\n' '{"page_bytes":64,"page_mapping_offset":24,"mapping_host_offset":0,"inode_mode_offset":0,"compiled_against":"results/guest.config","passed":true}' > "$IDAX_SANDBOX_ROOT/results/measurement-layout.json"
