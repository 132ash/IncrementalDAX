import os
from pathlib import Path
import subprocess
def run(*args):subprocess.run(list(args),check=True)
root=Path('/mnt/p08-reference');root.mkdir(parents=True,exist_ok=True)
native_dax='idax.native_dax=1' in Path('/proc/cmdline').read_text()
device='/dev/pmem0' if native_dax else '/dev/vdb'
run('mount','-o','dax=always' if native_dax else 'defaults',device,str(root))
for probe,extra in [('p07-functional-correctness',['24000']),('p08-semantics',[]),('p08-direct-reference',[])]:
    run('/host/build/'+probe,str(root),*extra)
for seed in (321,1024,2026,90210,98765):
    run('/opt/xfstests/ltp/fsx','-N','20000','-S',str(seed),str(root/f'fsx-{seed}'))
run('/opt/xfstests/ltp/fsstress','-d',str(root/'fsstress'),'-n','4000','-p','8','-s','321')
run('umount',str(root));run('e2fsck','-fn',device)
print('P08_REFERENCE_PASS',flush=True)
