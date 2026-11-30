#!/usr/bin/env python3
"""Run the final footprint matrix and controlled ablations sequentially."""
import argparse
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[2]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--min-native-bytes',type=int,default=524288)
    p.add_argument('--dense-hint-bytes',type=int,default=65536)
    a=p.parse_args()
    output=a.output.resolve()
    base=['--reclaim','inference','--source-policy','adaptive','--min-native-bytes',str(a.min_native_bytes),'--dense-hint-bytes',str(a.dense_hint_bytes)]
    fixture=ROOT/'build/memory-layout-files/fixture.ext4'
    jobs=[('kasan',['--stage','smoke','branch','--systems','native','--rounds','3','--profile','kasan'],None),
          ('final',['--stage','app','app-branch','access','sparse','branch','--systems','n0','native','overlaybd','--rounds','3'],fixture),
          ('cache-observation',['--stage','app','app-branch','--systems','overlaybd','--rounds','1','--detail-cache'],fixture),
          ('native-observation',['--stage','app','--systems','native','--rounds','1','--detail-cache'],fixture)]
    for name,option,value in [('compact','--compact','off'),('reclaim','--reclaim','off'),
                              ('descriptors','--descriptors','full'),('source-policy','--source-policy','full'),
                              ('small-files','--min-native-bytes','0')]:
        jobs.append(('ablations/'+name,['--stage','app','--systems','native','--rounds','1',option,value],fixture))
    jobs += [('ablations/hint-cache',['--stage','access','sparse','--systems','native','--rounds','1','--hint-cache','off'],None),
             ('ablations/fine-windows',['--stage','app','access','sparse','--systems','native','--rounds','1','--dense-hint-bytes','262144'],fixture),
             ('ablations/layout',['--stage','app','--systems','native','overlaybd','--rounds','1'],ROOT/'build/memory-layout-original/fixture.ext4'),
             ('staggered',['--stage','app-branch','--systems','native','--rounds','1','--reclaim','budget','--stagger-ms','250'],fixture),
             ('rollout-final',['--stage','rollout','--systems','native','--rounds','1'],None)]
    for name,options,disk in jobs:
        destination=output/name
        if destination.exists():raise FileExistsError(destination)
        command=[sys.executable,str(ROOT/'performance/scripts/demand_fanout_lab.py'),'--output',str(destination),*base,*options]
        if disk:command+=['--fixture-disk',str(disk)]
        print('BEGIN',name,flush=True)
        subprocess.run(command,cwd=ROOT,check=True)
        print('DONE',name,flush=True)
    subprocess.run([sys.executable,str(ROOT/'performance/scripts/memory_results.py'),str(output/'final'),
                    '--cache',str(output/'cache-observation')],cwd=ROOT,check=True)


if __name__=='__main__':main()
