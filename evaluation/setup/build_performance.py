"""Build one switchable server against the b16 kernel, Firecracker and guest tools.

Source IDAX_sandbox/scripts/env.sh first. Leave both historical workspaces intact.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from IDAX_sandbox.scripts import build_manifest
from IDAX_sandbox.scripts.prepare import ROOT
from IDAX_sandbox.scripts.ram_pack import server, storage

BASE = ROOT / 'build/hf-zero-pte/integrated'
BUILD = ROOT / 'build/p16'
PATCH = Path(__file__).with_name('hf_handoff.patch')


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


def build():
    BUILD.mkdir(exist_ok=True)
    if (BUILD / 'integrated').exists():
        raise FileExistsError('p16 build already exists, preserve the original before rebuilding')
    parent = build_manifest.load_manifest(BASE / 'build-manifest.json', 'integrated')
    target = BUILD / 'cargo'
    if not target.exists():
        shutil.copytree(ROOT / 'build/integrated/cargo', target, symlinks=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(target), CARGO_BUILD_JOBS='12')
    command = ['cargo', 'build', '--release', '--offline', '--locked', '-p', 'agentenv', '--bin', 'server']
    with TemporaryDirectory(dir=BUILD) as tmp:
        tree = Path(tmp) / 'agentenv'
        prepare(tree)
        subprocess.run(command, env=env, cwd=tree, check=True)
        for package, group in [('overlaybd', 'ram_pack'), ('agentenv', 'sandbox::firecracker::broker::tests'),
                               ('agentenv', 'sandbox::firecracker::overlaybd_snapshot::tests')]:
            subprocess.run(['cargo', 'test', '--release', '--offline', '--locked', '-p', package, '--lib', group],
                           env=env, cwd=tree, check=True)
        stage = Path(tmp) / 'integrated'
        shutil.copytree(BASE, stage, symlinks=True)
        shutil.copy2(target / 'release/server', stage / 'cargo/release/server')
        records = build_manifest.artifacts(stage, 'integrated')
        info = dict(parent, artifacts=records, build_command=command,
                    elf_ids=build_manifest.elf_ids(stage, records), parent_build_id=parent['build_id'])
        info['server_sources'] = sorted(str(p.relative_to(ROOT.parent))
                                        for p in [Path(__file__).resolve(), *(ROOT/'src/agentenv').glob('*.rs'),
                                                  ROOT/'src/storage/ram_pack.rs', ROOT/'scripts/ram_pack.py', PATCH])
        info['build_id'] = build_manifest.build_identity(info)
        (stage/'build-manifest.json').write_text(json.dumps(info, indent=2)+'\n')
        stage.rename(BUILD/'integrated')
    print(build_manifest.load_manifest(BUILD/'integrated/build-manifest.json', 'integrated')['build_id'])


if __name__ == '__main__':
    build()
