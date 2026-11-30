#!/usr/bin/env python3
"""Compile or inspect a portable startup catalog for an immutable packed image."""
import argparse
import json
import os
from pathlib import Path
import shutil
import tempfile
from native_e1 import ROOT,Native,run
from native_stages import durable
from prepared_catalog import PreparedCatalog,compile_catalog,policy


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=['compile','inspect'])
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--manifest',type=Path)
    parser.add_argument('--packed',type=Path)
    parser.add_argument('--raw',type=Path,required=True)
    parser.add_argument('--min-native-bytes',type=int,default=524288)
    parser.add_argument('--descriptors',choices=['full','trained','demand'],default='trained')
    parser.add_argument('--source-policy',choices=['full','adaptive'],default='adaptive')
    parser.add_argument('--dense-hint-bytes',type=int,default=65536)
    parser.add_argument('--hint-cache',choices=['on','off'],default='on')
    parser.add_argument('--source-bindings',choices=['windows','envelope'],default='envelope')
    parser.add_argument('--keep-empty',action='store_true')
    args=parser.parse_args()
    configuration=policy(args);image_bytes=args.raw.stat().st_size
    if args.operation=='inspect':
        product=PreparedCatalog(args.output,configuration,image_bytes)
        try:
            if args.packed:
                fds=product.associate([args.packed/'base.data'])
                for fd in fds:os.close(fd)
            print(json.dumps(dict(bytes=args.output.stat().st_size,load_ns=product.load_ns,
                records=product.count,sources=len(product.meta['sources']),windows=len(product.meta['windows']),
                generation=product.meta['artifact_generation'],policy=configuration),indent=2))
        finally:product.close()
        return
    if not args.manifest or not args.packed:parser.error('compile requires --manifest and --packed')
    if args.output.exists():parser.error('output already exists')
    args.output.parent.mkdir(parents=True,exist_ok=True)
    work=Path(tempfile.mkdtemp(prefix='startup-compile-',dir=ROOT/'runtime'));backend=None
    try:
        layouts=json.loads(args.manifest.read_text())['files']
        backend=Native(work/'backend',args.packed.resolve(),image_bytes=image_bytes,direct_io=True)
        paths=[row['file'] for row in json.loads((backend.directory/'image.json').read_text())['lowers']]
        result=compile_catalog(args.output,backend,layouts,image_bytes,paths,configuration,
            omit_empty=not args.keep_empty,raw=args.raw)
        durable(args.output.with_suffix('.preparation.json'),result)
        print(json.dumps(result,indent=2))
    finally:
        if backend:backend.close()
        run('sudo','-n','rm','-rf','--',work)

if __name__=='__main__':main()
