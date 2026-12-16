"""Build the shared S/C broker from a verified integrated installation, offline."""
import argparse
import json
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
from IDAX_sandbox.scripts import build_manifest as manifest
from IDAX_sandbox.scripts.prepare import LOCK, ROOT, file_sha256, validate_source

BASE = ROOT / 'build/integrated'
FAIR = ROOT / 'build/fair/integrated'
SERVER = ROOT / 'vendor/agentenv'
MODULES = ROOT / 'src/agentenv'


def source_digest():
    digest = sha256()
    for p in sorted(SERVER.rglob('*')):
        local = p.relative_to(SERVER)
        if local.parts[0] == '.git' or not p.is_file():
            continue
        if local.parent == Path('src/sandbox/firecracker') and (MODULES / local.name).is_file():
            continue
        digest.update(f'{local} {file_sha256(p)}\n'.encode())
    return digest.hexdigest()


def build(*, hf_next=False):
    destination = ROOT / 'build/hf-next/integrated' if hf_next else FAIR
    patch = Path(__file__).resolve().with_name('hf_handoff.patch')
    original = BASE / 'build-manifest.json'
    data = manifest.load_manifest(original, 'integrated', verify=True)
    validate_source(SERVER, dict(LOCK['agentenv'], patch=LOCK['storage_patch']))
    if data['inputs'] != manifest.build_inputs(BASE, 'integrated', data['dependency_locks']):
        raise ValueError('integrated build inputs differ from the verified installation')
    if subprocess.check_output(['rustc', '-V'], text=True).strip() != data['rustc']:
        raise ValueError('source IDAX_sandbox/scripts/env.sh before building')
    destination.parent.mkdir(parents=True, exist_ok=True)
    modules = sorted(MODULES.glob('*.rs'))
    data['parent_build_id'] = data['build_id']
    data['integrated_workspace_sha256'] = source_digest()
    data['inputs'].update({str(p.relative_to(REPO)): file_sha256(p) for p in modules})
    if hf_next:
        data['inputs'][str(patch.relative_to(REPO))] = file_sha256(patch)
    data['build_command'] = ['cargo', 'build', '--release', '--locked', '--offline',
                             '-p', 'agentenv', '--bin', 'server']
    existing = destination / 'build-manifest.json'
    if existing.exists():
        previous = manifest.load_manifest(existing, 'integrated', verify=True)
        if any(data[k] != previous[k] for k in ('parent_build_id', 'inputs', 'build_command',
                                                'integrated_workspace_sha256')):
            raise ValueError('fair integrated build already exists with different inputs')
        print(existing, previous['build_id'])
        return
    # A separate Cargo cache avoids replacing even a hard link of the old server.
    with tempfile.TemporaryDirectory(prefix='idax-fair-') as temporary:
        workspace = Path(temporary) / 'agentenv'
        shutil.copytree(SERVER, workspace, symlinks=True)
        for module in modules:
            shutil.copyfile(module, workspace / 'src/sandbox/firecracker' / module.name)
        if hf_next:
            subprocess.run(['patch', '--fuzz=0', '-p0', '-i', patch], check=True,
                           cwd=workspace / 'src/sandbox/firecracker')
            if file_sha256(patch) != data['inputs'][str(patch.relative_to(REPO))]:
                raise ValueError('measurement patch changed during build')
        target = Path(temporary) / 'cargo'
        if (BASE / 'cargo/release/deps').exists():
            subprocess.run(['cp', '-a', BASE / 'cargo', target], check=True)
        env = dict(os.environ, CARGO_TARGET_DIR=str(target))
        subprocess.run(data['build_command'], cwd=workspace, env=env, check=True)
        subprocess.run(['cargo', 'test', '--release', '--locked', '--offline', '-p', 'agentenv',
                        '--lib', 'sandbox::firecracker::broker::tests'], cwd=workspace, env=env, check=True)
        if any(file_sha256(p) != data['inputs'][str(p.relative_to(REPO))] for p in modules):
            raise ValueError('integrated broker changed during build')
        for key, artifact in data['artifacts'].items():
            rel = Path(artifact['path'])
            if rel.parts[0] == 'assets':
                continue
            origin = target / 'release/server' if key == 'server' else BASE / rel
            (destination / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, destination / rel)
        for name in ('overlaybd', 'regctl'):
            shutil.copytree(BASE / 'assets' / name, destination / 'assets' / name, dirs_exist_ok=True)
    data['artifacts'] = manifest.artifacts(destination, 'integrated')
    data['elf_ids'] = manifest.elf_ids(destination, data['artifacts'])
    data['build_id'] = manifest.build_identity(data)
    manifest.load_manifest(original, 'integrated', verify=True)
    existing.write_text(json.dumps(data, indent=2) + '\n')
    print(existing, manifest.load_manifest(existing, 'integrated', verify=True)['build_id'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hf-next', action='store_true', help='independent build with handoff counters by source')
    build(hf_next=parser.parse_args().hf_next)
