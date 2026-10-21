# Source this file from Bash: source /path/to/incremental-dax/env.sh
# All development paths are project-local; no system toolchain is replaced.
export DAX_WORK="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export RUSTUP_HOME="$DAX_WORK/toolchains/rust/rustup"
export CARGO_HOME="$DAX_WORK/toolchains/rust/cargo"
export PATH="$CARGO_HOME/bin:$PATH"
export DAX_KERNEL="$DAX_WORK/linux/vendor/linux"
cd -- "$DAX_WORK"
