#!/usr/bin/env bash
# One independent upstream build and one shared integrated build.
set -euo pipefail
scripts=$(cd -- "$(dirname -- "$0")" && pwd)
usage() { echo "Usage: $0 [--flavor upstream|integrated|all]"; }
case "${1:-}" in
    "") flavor=integrated ;;
    --help|-h) usage; exit 0 ;;
    --flavor) [[ $# == 2 ]] || { usage >&2; exit 2; }; flavor=$2 ;;
    *) usage >&2; exit 2 ;;
esac
case "$flavor" in
    all)
        bash "$scripts/build.sh" --flavor upstream
        exec bash "$scripts/build.sh" --flavor integrated ;;
    upstream|integrated) export IDAX_BUILD_FLAVOR="$flavor" ;;
    *) usage >&2; exit 2 ;;
esac
source "$scripts/env.sh"
mkdir -p "$IDAX_BUILD_ROOT" "$IDAX_SANDBOX_ROOT/runtime" "$IDAX_SANDBOX_ROOT/results"
exec 9>"$IDAX_BUILD_ROOT/build.lock"
flock -n 9 || { echo "Another $flavor build is running." >&2; exit 1; }
python3 "$scripts/prepare.py" --flavor "$flavor"
if [[ $flavor == integrated ]]; then
    python3 "$scripts/apply-guest.py"
    python3 "$scripts/apply-storage.py"
    python3 "$scripts/apply-agentenv.py"
    bash "$scripts/build-kernel.sh"
    bash "$scripts/build-host.sh"
    bash "$scripts/build-firecracker.sh"
    cargo build --release --locked --manifest-path "$IDAX_SANDBOX_ROOT/Cargo.toml"
    cargo build --release --locked --target x86_64-unknown-linux-musl \
        --manifest-path "$IDAX_SANDBOX_ROOT/src/guest-helper/Cargo.toml"
    bash "$scripts/build-tools.sh"
    bash "$scripts/check-layout.sh"
fi
cargo build --release --locked --manifest-path "$IDAX_AGENTENV_ROOT/Cargo.toml" \
    -p agentenv --bin server -p aenv --bin aenv -p uvm-ublk-daemon --bin uvm-ublk-daemon
python3 "$scripts/build_manifest.py" --flavor "$flavor"
