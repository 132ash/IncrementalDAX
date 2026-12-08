#!/usr/bin/env python3
"""Serial benchmark cells. Never overwrite failed or historical evidence."""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[4]
EXPERIMENT=ROOT/'improvements/rust_broker/experiment'
CELLS={'phase1-prefix':'phase1.py','b2':'b2.py','b1-xarray':'b1_xarray.py','b1-sphinx':'b1_sphinx.py',
       'b1-prettier':'b1_prettier.py','b1-late':'b1_late.py','b3-generations':'b3_generations.py','b3-selective':'b3_selective.py'}
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('cells',choices=list(CELLS),nargs='+');parser.add_argument('--combined',choices=['on','off'],default='on')
parser.add_argument('--suffix',default='')
args=parser.parse_args()
for cell in args.cells:
    output=EXPERIMENT/'results'/(cell+args.suffix)
    if output.exists():raise SystemExit('Refusing to overwrite '+str(output))
    print('START '+str(output),flush=True)
    with (ROOT/'build'/('rust-broker-'+cell+args.suffix+'.log')).open('w') as log:
        subprocess.run([sys.executable,str(ROOT/'scripts/benchmark.py'),'--output-dir',str(output),
            '--env','IDAX_BENCH_COMBINED='+args.combined,
            '--test-script','improvements/rust_broker/experiment/scripts/'+CELLS[cell]],stdout=log,stderr=subprocess.STDOUT,check=True)
    print('PASS '+cell,flush=True)
