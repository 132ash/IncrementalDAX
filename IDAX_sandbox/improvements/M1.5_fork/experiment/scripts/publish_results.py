#!/usr/bin/env python3
"""Replace the latest result index only with fully checked M1.5 evidence."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

EXPERIMENT=Path(__file__).resolve().parents[1]
ROOT=EXPERIMENT.parents[2]


def main():
    source=EXPERIMENT/'results';formal=source/'phase3';latest=ROOT/'results'
    checks=json.loads((source/'validation.json').read_text())
    cleanup=json.loads((source/'cleanup.json').read_text())
    p3=json.loads((source/'regression/p3-lab.json').read_text())
    p4=json.loads((formal/'p4-lab.json').read_text())
    assert checks['passed'] and cleanup['passed'] and p3['passed'] and p4['passed']
    assert p4['all_branch_patches_byte_equal'] and p4['tool_exit_codes_equal'] and p4['pytest_count_vectors_equal']
    assert [(r['round'],r['mode']) for r in p4['runs']]==[(1,'overlaybd'),(1,'idax'),(2,'idax'),(2,'overlaybd')]
    assert all(r['actions']==104 and r['body_direct_io_verified'] and not any(r['cleanup'].values()) for r in p4['runs'])
    tests=json.loads((formal/'task-tests.json').read_text())
    groups={}
    for row in tests:groups.setdefault((row['mode'],row['round']),set()).add((row['branch'],row['log']))
    assert len(groups)==4 and all(len(paths)==22 for paths in groups.values())
    for name in ('p4-lab.json','comparison.json','comparison.md','memory-stages.svg','task-tests.json','benchmark-host.json'):
        shutil.copyfile(formal/name,latest/name)
    for name in ('p3-lab.json','source-identity.json'):
        shutil.copyfile(source/'regression'/name,latest/name)
    for name in ('validation.json','cleanup.json'):
        shutil.copyfile(source/name,latest/name)
    for path in (formal/'task-output').glob('*.diff'):
        shutil.copyfile(path,latest/'task-output'/path.name)
    subprocess.run([sys.executable,str(ROOT/'scripts/export-evidence.py')],check=True,stdout=subprocess.DEVNULL)
    evidence=source/'regression/evidence';evidence.mkdir(exist_ok=True)
    index=json.loads((latest/'evidence/index.json').read_text())
    for row in index:
        if row['phase']=='p3':shutil.copyfile(latest/'evidence'/row['csv'],evidence/row['csv'])
    (evidence/'index.json').write_text(json.dumps([r for r in index if r['phase']=='p3'],indent=2)+'\n')
    print('Published checked M1.5 P3/P4 evidence and comparison to IDAX_sandbox/results.')


if __name__=='__main__':main()
