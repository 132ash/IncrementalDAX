#!/usr/bin/env bash
# Source without changing the caller's directory or system toolchain.
IDAX_SANDBOX_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
IDAX_REPO_ROOT="$(cd -- "$IDAX_SANDBOX_ROOT/.." && pwd)"
export RUSTUP_HOME="$IDAX_REPO_ROOT/idaxfs/toolchains/rust/rustup"
export CARGO_HOME="$IDAX_REPO_ROOT/idaxfs/toolchains/rust/cargo"
export PATH="$CARGO_HOME/bin:$PATH"
export RUSTUP_TOOLCHAIN=1.94.0
export CARGO_TARGET_DIR="$IDAX_SANDBOX_ROOT/build/cargo"
export IDAX_SANDBOX_ROOT IDAX_REPO_ROOT
