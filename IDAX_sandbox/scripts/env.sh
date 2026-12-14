#!/usr/bin/env bash
# Source without changing the caller's directory or system toolchain.
IDAX_SANDBOX_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
IDAX_REPO_ROOT="$(cd -- "$IDAX_SANDBOX_ROOT/.." && pwd)"
if [[ -x "$IDAX_REPO_ROOT/idaxfs/toolchains/rust/cargo/bin/cargo" ]]; then
    export RUSTUP_HOME="$IDAX_REPO_ROOT/idaxfs/toolchains/rust/rustup"
    export CARGO_HOME="$IDAX_REPO_ROOT/idaxfs/toolchains/rust/cargo"
    export PATH="$CARGO_HOME/bin:$PATH"
fi
export RUSTUP_TOOLCHAIN=1.94.0
export IDAX_BUILD_FLAVOR=${IDAX_BUILD_FLAVOR:-integrated}
case "$IDAX_BUILD_FLAVOR" in
    upstream) IDAX_AGENTENV_ROOT="$IDAX_SANDBOX_ROOT/vendor/agentenv-upstream" ;;
    integrated) IDAX_AGENTENV_ROOT="$IDAX_SANDBOX_ROOT/vendor/agentenv" ;;
    *) echo "Invalid build flavor: $IDAX_BUILD_FLAVOR" >&2; return 2 ;;
esac
export IDAX_BUILD_ROOT="$IDAX_SANDBOX_ROOT/build/$IDAX_BUILD_FLAVOR"
export CARGO_TARGET_DIR="$IDAX_BUILD_ROOT/cargo"
export IDAX_SANDBOX_ROOT IDAX_REPO_ROOT IDAX_AGENTENV_ROOT
