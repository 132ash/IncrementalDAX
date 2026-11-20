#!/usr/bin/env python3
"""Build the IDAX host modules in a separate copy of the running host source."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path,
                        default=Path('/lib/modules') / os.uname().release / 'build')
    parser.add_argument('--output', type=Path, default=ROOT / 'build/host-kvm')
    parser.add_argument('--localversion', default='+')
    parser.add_argument('--jobs', type=int, default=8)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    source = subprocess.check_output(['sudo', '-n', 'readlink', '-f', str(args.source)], text=True).strip()
    git = ['sudo', '-n', 'git', '-c', f'safe.directory={source}', '-C', source]
    tree = output / 'source'
    record = output / 'source.json'
    if not tree.exists():
        tree.mkdir()
        archive = subprocess.Popen(git + ['archive', 'HEAD'], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=archive.stdout, mode='r|') as tar:
            tar.extractall(tree, filter='data')
        if archive.wait():
            raise RuntimeError('host source archive failed')
        for name in ('.config', 'Module.symvers'):
            (tree / name).write_bytes(subprocess.check_output(['sudo', '-n', 'cat', f'{source}/{name}']))
        record.write_text(json.dumps(dict(source=source, source_reference='HEAD archive',
            running_kernel=os.uname().release, localversion=args.localversion), indent=2) + '\n')
    for name in ('0001-idax-seal-slot.patch', '0002-idax-source-prefetch.patch'):
        patch = ROOT / 'linux/host-kvm' / name
        command = ['git', 'apply']
        if subprocess.run(command + ['--reverse', '--check', str(patch)], cwd=tree,
                          capture_output=True).returncode:
            subprocess.run(command + ['--check', str(patch)], cwd=tree, check=True)
            subprocess.run(command + [str(patch)], cwd=tree, check=True)
    make = ['make', '-C', str(tree), f'-j{args.jobs}', f'LOCALVERSION={args.localversion}']
    subprocess.run(make + ['olddefconfig', 'modules_prepare'], check=True)
    subprocess.run(make + ['M=arch/x86/kvm', 'modules'], check=True)
    release = subprocess.check_output(['modinfo', '-F', 'vermagic',
        str(tree / 'arch/x86/kvm/kvm.ko')], text=True).split()[0]
    if release != os.uname().release:
        raise RuntimeError(f'module release {release} differs from host {os.uname().release}')
    print(tree / 'arch/x86/kvm')


if __name__ == '__main__':
    main()
