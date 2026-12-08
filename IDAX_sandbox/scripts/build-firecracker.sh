#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
python3 "$IDAX_SANDBOX_ROOT/scripts/apply-firecracker.py"
rustup target add x86_64-unknown-linux-musl
# musl's libc headers and the host's exported Linux UAPI headers are separate.
mkdir -p "$IDAX_SANDBOX_ROOT/build/musl-include"
for header in linux asm-generic; do
    ln -sfn "/usr/include/$header" "$IDAX_SANDBOX_ROOT/build/musl-include/$header"
done
ln -sfn /usr/include/x86_64-linux-gnu/asm "$IDAX_SANDBOX_ROOT/build/musl-include/asm"
cd "$IDAX_SANDBOX_ROOT/vendor/firecracker"
export CARGO_TARGET_DIR="$IDAX_SANDBOX_ROOT/build/firecracker-target"
export CFLAGS_x86_64_unknown_linux_musl="-I$IDAX_SANDBOX_ROOT/build/musl-include"
cargo build --release --locked --target x86_64-unknown-linux-musl -p firecracker
