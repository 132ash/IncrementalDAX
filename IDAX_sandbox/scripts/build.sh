#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
mkdir -p "$IDAX_SANDBOX_ROOT"/{build,results,runtime,patches}
python3 "$IDAX_SANDBOX_ROOT/scripts/prepare.py"
python3 "$IDAX_SANDBOX_ROOT/scripts/apply-guest.py"
python3 "$IDAX_SANDBOX_ROOT/scripts/apply-storage.py"
python3 "$IDAX_SANDBOX_ROOT/scripts/apply-agentenv.py"
bash "$IDAX_SANDBOX_ROOT/scripts/build-kernel.sh"
bash "$IDAX_SANDBOX_ROOT/scripts/build-host.sh"
bash "$IDAX_SANDBOX_ROOT/scripts/build-firecracker.sh"
cargo build --release --locked --manifest-path "$IDAX_SANDBOX_ROOT/Cargo.toml"
cargo build --release --locked --manifest-path "$IDAX_SANDBOX_ROOT/vendor/agentenv/Cargo.toml" \
    -p agentenv --bin server -p aenv --bin aenv -p uvm-ublk-daemon --bin uvm-ublk-daemon
cargo build --release --locked --target x86_64-unknown-linux-musl \
    --manifest-path "$IDAX_SANDBOX_ROOT/src/guest-helper/Cargo.toml"
bash "$IDAX_SANDBOX_ROOT/scripts/prepare-assets.sh"
bash "$IDAX_SANDBOX_ROOT/scripts/build-tools.sh"
bash "$IDAX_SANDBOX_ROOT/scripts/check-layout.sh"
