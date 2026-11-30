#!/usr/bin/env python3
"""Build and read back the shared synthetic fixture disk without digests."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('exports',type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--inventory',required=True,type=Path)
    args=parser.parse_args();root=Path(__file__).resolve().parents[2]
    work=Path(tempfile.mkdtemp(prefix='checkpoint-inputs-',dir=root/'runtime'))
    tree=work/'files';tree.mkdir();mounted=False;mount=work/'mounted';mount.mkdir()
    output=args.output.resolve();rows=[]
    try:
        for stage in ('trajectory-b','startup-read','write-regression'):
            shutil.copytree(args.exports/stage/'fixture',tree/stage,copy_function=os.link)
        with output.open('xb') as stream:stream.truncate(6<<30)
        subprocess.run(['mkfs.ext4','-q','-F','-b','4096','-E','lazy_itable_init=0,lazy_journal_init=0',
            '-d',str(tree),str(output)],check=True)
        with output.open('rb') as stream:os.fsync(stream.fileno())
        subprocess.run(['sudo','-n','mount','-o','loop,ro,noload',str(output),str(mount)],check=True);mounted=True
        for source in sorted(p for p in tree.rglob('*') if p.is_file()):
            relative=source.relative_to(tree);target=mount/relative
            with source.open('rb') as left,target.open('rb') as right:
                while True:
                    a,b=left.read(1<<20),right.read(1<<20)
                    assert a==b,relative
                    if not a:break
            rows.append(dict(path=str(relative),bytes=source.stat().st_size,byte_equal=True))
        args.inventory.write_text(json.dumps(dict(disk=str(output),bytes=output.stat().st_size,
            mount='ro,noload',files=rows),indent=2)+'\n')
        print(len(rows),'fixture files verified by direct byte comparison',flush=True)
    finally:
        if mounted:subprocess.run(['sudo','-n','umount',str(mount)],check=True)
        shutil.rmtree(work)


if __name__=='__main__':main()
