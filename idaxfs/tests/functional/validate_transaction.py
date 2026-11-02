#!/usr/bin/env python3
"""Run existing storage/recovery/sharing/native checks against frozen artifacts."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from validation_runtime import configure

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kind', choices=('storage', 'sharing', 'recovery', 'native'), required=True)
    p.add_argument('--host', type=Path, required=True)
    p.add_argument('--kernel', type=Path)
    args, remaining = p.parse_known_args()
    script = (ROOT/'tests/functional/reference.py' if args.kind == 'native'
              else ROOT/f'tests/guest/filesystem/{"prototype" if args.kind == "storage" else args.kind}.py')
    sys.path.insert(0, str(script.parent))
    spec = importlib.util.spec_from_file_location('p11_'+args.kind, script)
    suite = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(suite)
    configure(suite, args.host, args.kernel)
    sys.argv = [sys.argv[0], *remaining]
    suite.main()
    option = '--output' if args.kind == 'native' else '--validation-dir'
    output = Path(remaining[remaining.index(option)+1])
    summary_path = output/'summary.json'
    if summary_path.exists():
        summary = json.loads(summary_path.read_text())
        summary['host_binary_sha256'] = {name: hashlib.sha256((args.host/name).read_bytes()).hexdigest()
                                        for name in ('idax-control', 'idax-overlaybd')}
        if args.kernel:
            summary['kernel_sha256'] = hashlib.sha256(args.kernel.read_bytes()).hexdigest()
            summary['kernel_path'] = str(args.kernel.resolve())
        summary_path.write_text(json.dumps(summary, indent=2)+'\n')


if __name__ == '__main__':
    main()
