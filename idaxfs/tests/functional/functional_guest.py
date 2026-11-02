"""Run lifecycle, userspace I/O and inode semantic checks in the guest."""
import json
import os
from pathlib import Path
import runpy
import subprocess

params = dict(word.split('=', 1) for word in Path('/proc/cmdline').read_text().split() if '=' in word)
work = Path('/host') / params['idax.run']
config = json.loads((work / 'p11-validation.json').read_text())
original_run = subprocess.run


def run(command, *args, **kwargs):
    result = original_run(command, *args, **kwargs)
    if isinstance(command, (list, tuple)) and str(command[0]) == '/host/build/p08-semantics':
        checked = original_run(['/host/build/p11-functional-semantics', command[1]],
                               check=True, capture_output=True, text=True, timeout=180)
        rows = [json.loads(line) for line in checked.stdout.splitlines()]
        assert len(rows) == 1 and rows[0]['test'] == 'single_page_semantics' and rows[0]['result'] == 'PASS'
        print('P11_SEMANTICS', json.dumps(rows[0]), flush=True)
    return result


if config.get('metadata_module') and params.get('idax.reference') != '1':
    original_run(['insmod', config['metadata_module']], check=True)
    log = original_run(['dmesg'], check=True, capture_output=True, text=True).stdout
    assert 'p11_metadata_check: passed 9 checks' in log
    original_run(['rmmod', 'p11_metadata_check'], check=True)
    print('P11_METADATA_CHECK', json.dumps(dict(result='PASS', checks=9,
                                              module=config['metadata_module'])), flush=True)
subprocess.run = run
runpy.run_path('/host/tests/functional/lifecycle_guest.py', run_name='__main__')
