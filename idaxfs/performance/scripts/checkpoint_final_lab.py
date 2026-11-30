#!/usr/bin/env python3
"""Rotate paired variants while booting a fresh isolated L1 for every sample."""
import argparse
import json
from pathlib import Path
import subprocess
import time
from native_e1 import ROOT,save


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--fixture-disk',type=Path,default=ROOT/'build/memory-layout-files/fixture.ext4')
    p.add_argument('--offline-catalog',type=Path,required=True)
    p.add_argument('--synthetic-fixture-disk',type=Path)
    p.add_argument('--stage',nargs='+',default=['trajectory-a','trajectory-b','trajectory-large'])
    p.add_argument('--systems',nargs='+',default=['c0','c1','overlaybd'])
    p.add_argument('--rounds',type=int,default=5);p.add_argument('--round-offset',type=int,default=0)
    p.add_argument('--ram-writeback',choices=['on','off'],default='on')
    p.add_argument('--catalog-retirement',choices=['auto','query'],default='auto')
    p.add_argument('--tool-diagnostic',action='store_true')
    p.add_argument('--resume',action='store_true')
    args=p.parse_args();output=args.output.resolve()
    output.mkdir(parents=True,exist_ok=args.resume)
    state=output/'matrix.json'
    records=json.loads(state.read_text())['jobs'] if args.resume and state.exists() else []
    def saved():save(state,dict(isolation='one fresh L1 per sample',jobs=records))
    for stage in args.stage:
        for n in range(args.round_offset,args.round_offset+args.rounds):
            index=n%len(args.systems)
            variants=args.systems[-index:]+args.systems[:-index] if index else args.systems
            for variant in variants:
                previous=[r for r in records if (r['stage'],r['pair'],r['variant'])==(stage,n+1,variant)]
                if previous and previous[-1].get('returncode')==0:continue
                destination=output/stage/f'pair-{n+1}'/variant/f'run-{len(previous)+1}'
                destination.parent.mkdir(parents=True,exist_ok=True)
                command=['/usr/bin/python3',str(ROOT/'performance/scripts/demand_fanout_lab.py'),
                    '--output',str(destination),'--stage',stage,'--systems',variant,'--rounds','1',
                    '--round-offset',str(n),'--fanout-pipeline','auto','--ram-writeback',args.ram_writeback,
                    '--package-systems',*args.systems,
                    '--catalog-retirement',args.catalog_retirement,
                    '--reporting-order','9','--reclaim','inference','--descriptors','trained',
                    '--source-policy','adaptive','--min-native-bytes','524288','--dense-hint-bytes','65536',
                    '--hint-cache','on','--startup-profile','timing','--catalog-format','prepared-binary',
                    '--omit-empty','--source-bindings','envelope','--prepare-mode','off']
                if stage=='trajectory-a':command.extend(['--fixture-disk',str(args.fixture_disk.resolve()),
                    '--offline-catalog',str(args.offline_catalog.resolve())])
                elif args.synthetic_fixture_disk:command.extend(['--fixture-disk',str(args.synthetic_fixture_disk.resolve()),
                    '--fixture-layout','checkpoint'])
                if args.tool_diagnostic:command.append('--tool-diagnostic')
                record=dict(stage=stage,pair=n+1,variant=variant,output=str(destination),relative_output=str(destination.relative_to(output)),command=command,
                    start_ns=time.time_ns());records.append(record);saved()
                with destination.with_suffix('.log').open('w') as log:
                    completed=subprocess.run(command,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT)
                record.update(end_ns=time.time_ns(),returncode=completed.returncode);saved()
                if completed.returncode:raise RuntimeError(dict(failed_sample=record))
                cleanup=json.loads((destination/'lab-cleanup.json').read_text())
                assert cleanup['runtime_removed'],cleanup
                print(stage,n+1,variant,'independent sample complete',flush=True)


if __name__=='__main__':main()
