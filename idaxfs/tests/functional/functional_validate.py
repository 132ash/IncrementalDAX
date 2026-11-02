#!/usr/bin/env python3
"""Validate lifecycle, fsx/fsstress, userspace I/O and inode semantics."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from validation_runtime import configure

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
HERE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', type=Path, required=True)
    parser.add_argument('--metadata-module', type=Path)
    own, remaining = parser.parse_known_args()
    spec = importlib.util.spec_from_file_location('p08_functional',
        ROOT / 'tests/functional/lifecycle.py')
    p08 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(p08)
    configure(p08.suite, own.host)
    module = own.metadata_module.resolve() if own.metadata_module else None
    if module and not module.is_relative_to(ROOT):
        parser.error('--metadata-module must be accessible through the /host mount')
    def initrd(work, name):
        script = work/'p11-functional-init.sh'
        shutil.copyfile(HERE/'functional_init.sh', script)
        (work/'p11-validation.json').write_text(json.dumps(dict(
            metadata_module='/host/'+str(module.relative_to(ROOT)) if module else None))+'\n')
        return p08.original_initrd(work, name, str(script.relative_to(ROOT)))
    p08.suite.initrd = initrd
    binary = ROOT/'build/p11-functional-semantics'
    subprocess.run(['cc', '-O2', '-g', '-static', '-pthread', '-Wall', '-Wextra', '-Werror',
                    str(HERE/'single_page_semantics.c'), '-o', str(binary)], check=True)
    sys.argv = [sys.argv[0], *remaining]
    p08.main()
    # Flags can occur anywhere, so obtain these two options from their positions.
    profile = remaining[remaining.index('--profile')+1] if '--profile' in remaining else 'basic'
    directory = Path(remaining[remaining.index('--validation-dir')+1])
    log = (directory/f'{profile}-parent.log').read_text()
    def extract(marker):
        return next(json.loads(line.split(marker+' ', 1)[1]) for line in log.splitlines() if marker+' ' in line)
    semantics = extract('P11_SEMANTICS')
    assert semantics['result'] == 'PASS' and semantics['checks'] > 0
    metadata = extract('P11_METADATA_CHECK') if module else None
    if metadata:
        assert metadata['result'] == 'PASS' and metadata['checks'] == 9
    path = directory/f'{profile}-summary.json'
    summary = json.loads(path.read_text())
    summary.update(single_page_semantics=semantics, inode_metadata_semantics=metadata,
                   single_page_probe_sha256=digest(binary), metadata_module_sha256=digest(module) if module else None,
                   host_binary_sha256={name: digest(own.host/name) for name in ('idax-control', 'idax-overlaybd')},
                   round11_harness_sha256={name: digest(HERE/name) for name in
                       ('functional_validate.py', 'functional_guest.py', 'functional_init.sh', 'validation_runtime.py')})
    path.write_text(json.dumps(summary, indent=2)+'\n')
    print(f'P11_VALIDATION_{summary["result"]} profile={profile}', flush=True)


if __name__ == '__main__':
    main()
