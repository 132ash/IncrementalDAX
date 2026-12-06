#!/usr/bin/env python3
"""Stage an installed perf ELF and its libraries for the isolated L1/L2 lab."""
import argparse
from pathlib import Path
import re
import shutil
import subprocess


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary',type=Path,help='actual perf ELF, not a distribution wrapper')
    args=parser.parse_args()
    binary=args.binary.resolve()
    with binary.open('rb') as stream:
        if stream.read(4)!=b'\x7fELF':parser.error('perf must be an ELF executable')
    root=Path(__file__).resolve().parents[2]/'build/round2-perf'
    (root/'lib').mkdir(parents=True,exist_ok=True)
    shutil.copy2(binary,root/'perf')
    linked=subprocess.check_output(['ldd',str(binary)],text=True)
    if 'not found' in linked:raise RuntimeError(linked)
    for name in re.findall(r'(?:=>\s+|^\s*)(/\S+)',linked,re.M):
        path=Path(name)
        shutil.copy2(path,root/'lib'/path.name)
    print(root)


if __name__=='__main__':main()
