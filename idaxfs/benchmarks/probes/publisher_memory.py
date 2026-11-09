#!/usr/bin/env python3
"""Independent allocator diagnostic; never used in formal VM timing."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'benchmarks/support'))
sys.path.insert(0, str(ROOT/'benchmarks/experiments'))
from memory import copy_catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    os.sched_setaffinity(0, set(range(34,44,2)))
    work = ROOT/'runtime/runs'/f'publisher-memory-{time.time_ns()}'
    (work/'tree').mkdir(parents=True)
    with (work/'tree/bench').open('wb') as stream:
        for _ in range(64): stream.write(b'Q'*(1 << 20))
    raw = work/'base.ext4'
    with raw.open('wb') as stream: stream.truncate(256 << 20)
    subprocess.run(['mkfs.ext4','-q','-F','-b','4096','-d',str(work/'tree'),str(raw)],check=True)
    subprocess.run(['e2fsck','-fn',str(raw)],check=True,capture_output=True)
    subprocess.run([str(ROOT/'target/release/idax-filesystem-fixture'),str(raw),str(work/'normalized')],check=True)
    manifest = json.loads((work/'normalized/manifest.json').read_text())
    binary = ROOT/'target/release/examples/publisher-memory'
    rows = []
    for repeat in range(3):
        catalog = work/f'catalog-{repeat}'
        copy_catalog(manifest['catalog'], catalog)
        row = json.loads(subprocess.check_output([str(binary),str(catalog)],text=True))
        assert row['result'] == 'PASS'
        rows.append(row)
    result = dict(result='PASS', samples=rows, work=str(work), fixture_disk_bytes=256 << 20,
        fixture_file_bytes=64 << 20, binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        command=[str(binary),'CATALOG'], isolated_diagnostic=True)
    (args.output/'summary.json').write_text(json.dumps(result,indent=2)+'\n')
    shutil.rmtree(work)
    print('PASS publisher memory diagnostic')


if __name__ == '__main__': main()
