#!/usr/bin/env python3
"""Run isolated benchmark cells serially, stopping at the first failed gate."""
import argparse
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[4]
EXPERIMENT=ROOT/'improvements/fork_compact/experiment'
CELLS={'f1-xarray':'f1_xarray.py','f1-sphinx':'f1_sphinx.py','f1-prettier':'f1_prettier.py',
       'f1-late':'late.py','f2':'f2.py','f3':'f3.py','f4':'f4.py',
       'handoff-density':'handoff_workloads.py','f1-sphinx-repeat':'f1_sphinx.py',
       'f2-final':'f2.py','f4-final':'f4.py'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cells',choices=list(CELLS),nargs='+')
    parser.add_argument('--suffix',default='',help='use a new directory for a repeat; never overwrite failed runs')
    args=parser.parse_args()
    for cell in args.cells:
        output=EXPERIMENT/'results'/(cell+args.suffix)
        if output.exists():raise SystemExit(f'Refusing to overwrite {output}')
        print('START '+str(output),flush=True)
        with (ROOT/'build'/('fork-compact-'+cell+args.suffix+'.log')).open('w') as log:
            subprocess.run([sys.executable,str(ROOT/'scripts/benchmark.py'),'--output-dir',str(output),
                '--test-script','improvements/fork_compact/experiment/scripts/'+CELLS[cell]],
                stdout=log,stderr=subprocess.STDOUT,check=True)
        print('PASS '+cell,flush=True)


if __name__=='__main__':main()
