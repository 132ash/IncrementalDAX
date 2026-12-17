"""Derive hf-zero from hf-next with only the Firecracker RAM exporter changed.

Run with python3 -B -m evaluation.setup.build_hf_zero --batch hf-zero-pte.
The generator, Cargo build and tests all run in an isolated copy.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from IDAX_sandbox.scripts import build_manifest as manifest
from IDAX_sandbox.scripts.prepare import LOCK, REPO, ROOT, file_sha256, git, validate_source


BASE = ROOT / 'build/integrated'
PARENT = ROOT / 'build/hf-next/integrated'
TREE = ROOT / 'vendor/firecracker'
PATCH = Path('patches/firecracker.patch')
LAST = Path('firecracker-integration-last')
MEMORY = 'src/vmm/src/vstate/memory.rs'
DEVICE = 'src/vmm/src/devices/idax.rs'
# prepare_source indexes the locked 90288c39 archive as a Git tree.
RELEASE_TREE = 'd069802e2d65b29b7da0e9b25411ea52c2e27ae6'
FLAGS = ['--release', '--locked', '--offline', '--target', LOCK['target']]
BUILD = ['cargo', 'build', *FLAGS, '-p', 'firecracker']
TESTS = [['cargo', 'test', *FLAGS, '-p', 'vmm', '--lib', 'vstate::memory::tests::' + name]
         for name in ('test_discarded', 'test_dirty_memory_ranges')]
FILES = ('config/sources.lock.json', 'scripts/apply-firecracker.py', 'scripts/firecracker_memory.py')


def environment(cache, parent):
    raw = subprocess.check_output(
        ['bash', '-ec', 'source "$1"; env -0', 'hf-zero', ROOT / 'scripts/env.sh'],
        env=dict(os.environ, IDAX_BUILD_FLAVOR='integrated'), text=True)
    env = dict(item.split('=', 1) for item in raw.split('\0') if item and not item.startswith('GIT_'))
    if (LOCK['target'] != 'x86_64-unknown-linux-musl'
            or subprocess.check_output(['rustc', '-V'], env=env, text=True).strip() != parent['rustc']):
        raise ValueError('Firecracker target or Rust toolchain differs from hf-next')
    env.update(CARGO_TARGET_DIR=str(cache), CARGO_NET_OFFLINE='true',
               CFLAGS_x86_64_unknown_linux_musl=f'-I{BASE}/musl-include')
    return env


def generate(work, env):
    tree, build = work / 'vendor/firecracker', work / 'build/integrated'
    shutil.copytree(TREE, tree, symlinks=True)
    shutil.copytree(BASE / LAST, build / LAST)
    shutil.copytree(ROOT / 'src/firecracker', work / 'src/firecracker')
    for name in FILES:
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, work / name)
    (build / PATCH).parent.mkdir()

    # Reverse the exact patch recorded in the parent. No local vendor edits
    # may enter the experiment through the copied tree or its Git index.
    validate_source(tree, LOCK['firecracker'])
    git(tree, 'apply', '--reverse', str(BASE / PATCH))
    if (git(tree, 'rev-parse', 'refs/idax/release') != RELEASE_TREE
            or git(tree, 'diff', '--name-only', 'refs/idax/release', '--')
            or git(tree, 'ls-files', '--others') != DEVICE):
        raise ValueError('unexpected Firecracker release or vendor edits')
    subprocess.run([sys.executable, '-B', work / 'scripts/apply-firecracker.py'], cwd=work, env=env, check=True)
    changed = set(git(tree, 'diff', '--name-only', 'refs/idax/release', '--').splitlines())
    hooks = {str(p.relative_to(BASE / LAST)) for p in (BASE / LAST).rglob('*') if p.is_file()}
    # A fresh integrated install can already have the current ZERO exporter.
    if (changed != hooks or git(tree, 'ls-files', '--others') != DEVICE
            or any(file_sha256(tree / p) != file_sha256(TREE / p) for p in (hooks | {DEVICE}) - {MEMORY})):
        raise ValueError('expected a change confined to the Firecracker RAM exporter')
    return tree, build / PATCH


def check_inputs(inputs):
    for name, digest in inputs.items():
        if file_sha256(REPO / name) != digest:
            raise ValueError('changed build input ' + name)


def check_artifacts(parent, records, *, exporter_changed):
    changed = {key for key, old in parent['artifacts'].items() if old['sha256'] != records[key]['sha256']}
    if changed - {'firecracker'} or (exporter_changed and not changed):
        raise ValueError(f'expected only the Firecracker binary to change, got {sorted(changed)}')


def build(output):
    original = PARENT / 'build-manifest.json'
    before = original.read_bytes()
    parent = manifest.load_manifest(original, 'integrated', verify=True)
    sources = [ROOT / name for name in (*FILES, 'scripts/env.sh', 'scripts/build-firecracker.sh')]
    sources.extend(p for p in (ROOT / 'src/firecracker').rglob('*') if p.is_file())
    sources.append(Path(__file__).resolve())
    inputs = parent['inputs'] | {str(p.relative_to(REPO)): file_sha256(p) for p in sources}
    check_inputs(inputs)
    validate_source(TREE, LOCK['firecracker'])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.hf-zero-', dir=output.parent) as directory:
        work = Path(directory)
        cache = work / 'firecracker-target'
        env = environment(cache, parent)
        tree, patch = generate(work, env)
        exporter_changed = file_sha256(tree / MEMORY) != file_sha256(TREE / MEMORY)
        data = dict(parent, parent_build_id=parent['build_id'], firecracker_release_tree=RELEASE_TREE,
                    build_command=BUILD, test_commands=TESTS,
                    inputs=inputs | {str((output / PATCH).relative_to(REPO)): file_sha256(patch)})
        if output.exists():
            previous = manifest.load_manifest(output / 'build-manifest.json', 'integrated', verify=True)
            check_inputs(previous['inputs'])
            check_artifacts(parent, previous['artifacts'], exporter_changed=exporter_changed)
            if any(previous.get(k) != v for k, v in data.items() if k not in ('artifacts', 'elf_ids', 'build_id')):
                raise ValueError('existing hf-zero build has different inputs')
            return previous['build_id']

        subprocess.run(['cp', '-a', BASE / 'firecracker-target', cache], check=True)
        subprocess.run(BUILD, cwd=tree, env=env, check=True)
        for command in TESTS:
            result = subprocess.run(command, cwd=tree, env=env, stdout=subprocess.PIPE, text=True)
            print(result.stdout, flush=True)
            result.check_returncode()
            if not re.search(r'test result: ok\. [1-9]\d* passed', result.stdout):
                raise ValueError('no passing tests matched ' + command[-1])

        # Publish a complete installation together. Copies keep the baseline's
        # hard links and inode timestamps intact even if a build fails.
        stage = work / 'integrated'
        shutil.copytree(PARENT, stage, symlinks=True)
        binary = parent['artifacts']['firecracker']['path']
        shutil.copy2(work / binary, stage / binary)
        (stage / PATCH).parent.mkdir()
        shutil.copy2(patch, stage / PATCH)
        data['artifacts'] = manifest.artifacts(stage, 'integrated')
        check_artifacts(parent, data['artifacts'], exporter_changed=exporter_changed)
        data['elf_ids'] = manifest.elf_ids(stage, data['artifacts'])
        data['build_id'] = manifest.build_identity(data)
        (stage / 'build-manifest.json').write_text(json.dumps(data, indent=2) + '\n')
        check_inputs(inputs)
        if original.read_bytes() != before or manifest.load_manifest(original, 'integrated', verify=True) != parent:
            raise ValueError('hf-next changed during the isolated build')
        stage.rename(output)
    return manifest.load_manifest(output / 'build-manifest.json', 'integrated', verify=True)['build_id']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', required=True)
    batch = parser.parse_args().batch
    if not re.fullmatch(r'hf-zero(?:-[a-zA-Z0-9_.-]+)?', batch):
        parser.error('use a separate hf-zero batch name')
    destination = ROOT / 'build' / batch / 'integrated'
    print(destination / 'build-manifest.json', build(destination))
