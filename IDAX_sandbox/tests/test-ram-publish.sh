#!/usr/bin/env bash
# Rebuild only in a disposable tree. No KVM, root privileges or network needed.
set -euo pipefail
source "$(dirname "$0")/../scripts/env.sh"
cd "$IDAX_REPO_ROOT"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
if [[ -d "$CARGO_TARGET_DIR/release" ]]; then
    cp -a --reflink=auto "$CARGO_TARGET_DIR" "$work/cargo"
fi
export CARGO_TARGET_DIR="$work/cargo"
python3 -B - "$work/agentenv" <<'PY'
from pathlib import Path
import shutil
import sys
from evaluation.setup.build_performance import prepare
from IDAX_sandbox.scripts import ram_publish

tree = Path(sys.argv[1])
prepare(tree)
ram_publish.prepare(tree)
dest = tree / ram_publish.BASE
shutil.copyfile("IDAX_sandbox/tests/ram_publish.rs", dest / "ram_publish_checks.rs")
with (dest / "ram_publish.rs").open("a") as source:
    source.write('\n#[cfg(test)]\n#[path = "ram_publish_checks.rs"]\nmod repository_tests;\n')
PY
cd "$work/agentenv"
IDAX_RAM_STREAM_HASH=on cargo test --offline --locked --release -p agentenv --lib -- \
    ram_publish posixfs::artifacts::tests posixfs::backend::tests \
    sandbox::firecracker::overlaybd_snapshot::tests
