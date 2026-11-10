#!/usr/bin/env python3
"""Archive small records and remove inactive, generated test directories."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]
RECORD_SUFFIXES = {'.json', '.jsonl', '.log', '.txt', '.sh', '.csv', '.strace', '.stdout', '.stderr'}


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def retain(directory, archive):
    """Keep records, without disks, binaries, sockets or extracted initramfs."""
    names = []
    with tarfile.open(archive, 'w:xz', preset=1) as tar:
        for path in sorted(directory.rglob('*')):
            if (path.is_file() and not path.is_symlink() and
                    'initramfs' not in path.parts and path.suffix in RECORD_SUFFIXES):
                name = str(path.relative_to(directory))
                tar.add(path, arcname=name, recursive=False)
                names.append(name)
    return names


def inactive(paths):
    # Read root-owned daemons as well as ordinary QEMU processes.
    code = '''import json,os,pathlib,sys
roots=[str(pathlib.Path(p).resolve())+'/' for p in sys.argv[1:]]
busy=[]
for proc in pathlib.Path('/proc').glob('[0-9]*'):
 for fd in list((proc/'fd').glob('*'))+[proc/'cwd']:
  try: target=os.readlink(fd)
  except (FileNotFoundError,ProcessLookupError): continue
  if any(target.rstrip('/')+'/'==r or target.startswith(r) for r in roots):
   busy.append(dict(pid=int(proc.name),path=target))
print(json.dumps(busy))'''
    busy = json.loads(subprocess.check_output(
        ['sudo', '-n', 'python3', '-c', code, *map(str, paths)], text=True))
    if busy:
        raise RuntimeError(f'test directories still in use: {busy}')
    mounts = subprocess.check_output(['findmnt', '-rn', '-o', 'TARGET,SOURCE'], text=True)
    if any(str(path) in mounts for path in paths):
        raise RuntimeError('a test directory is still mounted')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--legacy', action='store_true', required=True,
                        help='inspect the retired p04/p17/p19/a11/memory runs')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    pattern = re.compile(r'(?:p04|p17(?:-memory)?-(?:basic|kasan|kcsan)|p17-protect|p17m-[bk]|p19-probe|a11-[a-z]+|memory)-\d+$')
    paths = sorted(p for p in (ROOT / 'runtime/runs').iterdir()
                   if p.is_dir() and not p.is_symlink() and pattern.fullmatch(p.name))
    for name in ('evidence-review-20261109', 'reorganize-evidence-review'):
        path = ROOT / 'build' / name
        if path.is_dir():
            paths.append(path)
    inodes = set()
    rows = []
    for path in paths:
        count = allocated = 0
        for child in path.rglob('*'):
            st = child.lstat()
            count += 1
            if (st.st_dev, st.st_ino) not in inodes:
                inodes.add((st.st_dev, st.st_ino))
                allocated += st.st_blocks * 512
        rows.append(dict(path=str(path.relative_to(ROOT)), entries=count, allocated_bytes=allocated))
    result = dict(status='PLANNED', directories=rows,
                  allocated_bytes=sum(row['allocated_bytes'] for row in rows))
    if args.apply:
        inactive(paths)
        args.output.mkdir(parents=True, exist_ok=False)
        save(args.output / 'cleanup.json', result)
        for index, (path, row) in enumerate(zip(paths, rows)):
            archive = args.output / f'{index:03d}-{path.name}.tar.xz'
            row['records'] = retain(path, archive)
            row['archive'] = archive.name
            inactive([path])
            subprocess.run(['sudo', '-n', 'rm', '-rf', '--', str(path)], check=True)
            row['removed'] = not path.exists()
            save(args.output / 'cleanup.json', result)
        result['status'] = 'CLEANED'
        result['archive_bytes'] = sum(p.stat().st_size for p in args.output.glob('*.tar.xz'))
        result['kernel'] = os.uname().release
        result['kvm_modules'] = {p.parent.name: p.read_text().strip()
            for p in Path('/sys/module').glob('kvm*/srcversion')}
        save(args.output / 'cleanup.json', result)
    print(json.dumps({k: v for k, v in result.items() if k != 'directories'}, indent=2))
    print(f'{len(paths)} directories')


if __name__ == '__main__':
    main()
