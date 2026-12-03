#!/usr/bin/env python3
"""Prepare measurement hooks while verifying unchanged IDAX production files."""
import argparse
import json
from pathlib import Path
import shlex
import shutil
import struct
import subprocess

from experiment_support import ROOT, byte_equal, attributes, save, freeze

SOURCE = ROOT/'build/agent-performance/reference'
TARGET = ROOT/'build/agent-performance/idax'
HOOK = Path('performance/scripts/sparse_agent_guest.py')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--verify-only', action='store_true')
    p.add_argument('--freeze-current', action='store_true',
                   help='create a reference from the built workspace when no reference exists')
    args = p.parse_args()
    if args.freeze_current:
        if args.verify_only:
            p.error('--freeze-current and --verify-only are exclusive')
        freeze(SOURCE)
    if not TARGET.exists():
        if args.verify_only:
            raise FileNotFoundError(TARGET)
        shutil.copytree(SOURCE,TARGET,ignore=shutil.ignore_patterns('__pycache__'))
    if not byte_equal(ROOT/HOOK,TARGET/HOOK):
        if args.verify_only:
            raise ValueError('measurement hook differs from current source')
        shutil.copy2(ROOT/HOOK,TARGET/HOOK)
    rows = []
    for source in sorted(SOURCE.rglob('*')):
        if not source.is_file() or '__pycache__' in source.parts:
            continue
        relative = source.relative_to(SOURCE)
        if relative == HOOK:
            continue
        target = TARGET/relative
        if not byte_equal(source,target):
            raise ValueError('production copy differs: '+str(relative))
        rows.append(dict(path=str(relative),**attributes(target),byte_equal=True))
    layout = ROOT/'build/agent-performance/cache-layout'
    layout.mkdir(parents=True,exist_ok=True)
    config = Path('build/kernel-basic/.config')
    if not byte_equal(ROOT/config,TARGET/config):
        raise ValueError('kernel configuration for layout verification differs')
    if not args.verify_only:
        source = layout/'layout.c'
        source.write_text('#include <linux/mm_types.h>\n#include <linux/fs.h>\n'
            'const unsigned long cache_layout[] = {sizeof(struct page), offsetof(struct page, mapping), '
            'offsetof(struct address_space, host), offsetof(struct inode, i_mode)};\n')
        line=(ROOT/'build/kernel-basic/drivers/block/idax/.native_cache.o.cmd').read_text().splitlines()[0].split(':=',1)[1]
        command=[word for word in shlex.split(line) if not word.startswith('-Wp,-MMD,')]
        command=command[:command.index('-c')]+['-c','-o',str(layout/'layout.o'),str(source)]
        subprocess.run(command,cwd=ROOT/'build/kernel-basic',check=True)
        subprocess.run(['objcopy','--dump-section','.rodata='+str(layout/'layout.bin'),str(layout/'layout.o')],check=True)
        values=struct.unpack('4Q',(layout/'layout.bin').read_bytes())
        if values != (64,24,0,0):
            raise ValueError('update the guest observer for this kernel layout: '+str(values))
        save(layout/'layout.json',dict(zip(['page_size','page_mapping','mapping_host','inode_mode'],values)))
        save(layout/'command.json',dict(command=command,cwd=str(ROOT/'build/kernel-basic')))
    else:
        if json.loads((layout/'layout.json').read_text()) != dict(page_size=64,page_mapping=24,mapping_host=0,inode_mode=0):
            raise ValueError('kernel layout record differs')
    result=dict(source=str(SOURCE.relative_to(ROOT)),production_files_verified=len(rows),files=rows,
                changed=[str(HOOK)],hook=attributes(TARGET/HOOK),
                reason='ordinary-file I/O and guest file-cache observation hooks; production bytes unchanged')
    save(TARGET/'measurement.json',result)
    print(json.dumps(dict(production_files_verified=len(rows),measurement_hook_verified=True,kernel_layout_verified=True)))


if __name__=='__main__':
    main()
