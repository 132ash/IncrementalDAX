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
import subprocess
from IDAX_sandbox.scripts.prepare import ROOT
from IDAX_sandbox.scripts.ram_pack import server, storage

PATCH = ROOT / 'tests/hf_handoff.patch'


def prepare(tree):
    shutil.copytree(ROOT / 'vendor/agentenv', tree, symlinks=True, ignore=shutil.ignore_patterns('.git', 'target'))
    broker = tree / 'src/sandbox/firecracker'
    for module in (ROOT / 'src/agentenv').glob('*.rs'):
        shutil.copy2(module, broker / module.name)
    subprocess.run(['patch', '--fuzz=0', '-p0', '-i', PATCH], cwd=broker, check=True)

    def edits(root):
        def edit(name, old, new):
            path = root / name
            text = path.read_text()
            if text.count(old) != 1:
                raise ValueError(f'unexpected build input {name}')
            path.write_text(text.replace(old, new))
        return edit

    overlay = tree / 'storage/overlaybd/src'
    # The locked storage patch added an optional ImageConfig field. Fill it
    # in the legacy test fixtures so the overlaybd unit target compiles.
    for path in (overlay/'config.rs', overlay/'image/image_file.rs'):
        source, marker, tests = path.read_text().partition('#[cfg(test)]')
        if marker and 'native_index:' not in tests:
            path.write_text(source + marker + tests.replace('= ImageConfig {', '= ImageConfig { native_index: None,'))
    if not (overlay / 'lsmt/file/ram_pack.rs').exists():
        storage(edits(overlay))
    shutil.copy2(ROOT / 'src/storage/ram_pack.rs', overlay / 'lsmt/file/ram_pack.rs')
    if 'compact_ram_to' not in (broker / 'overlaybd_snapshot.rs').read_text():
        server(edits(tree))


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
