"""One disposable writeback-fault guest; expected terminal EIO needs no checkpoint."""
import ctypes as C
import importlib.util
import json
import os
from pathlib import Path
import subprocess

spec = importlib.util.spec_from_file_location('p11_a10_guest', '/host/tests/guest/private/guest_test.py')
a10 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a10)
params = dict(word.split('=', 1) for word in Path('/proc/cmdline').read_text().split() if '=' in word)
work = Path('/host')/params['idax.run']
config = json.loads((work/'config.json').read_text())
control = os.open('/dev/idax-control', os.O_RDWR)
view = a10.create(control, json.loads((work/'table1.json').read_text()))
a10.attach(control, view, '/dev/vdb')


class Resident(C.Structure):
    _fields_ = [('id', C.c_uint32), ('reserved', C.c_uint32), ('capacity', C.c_uint64)]


a10.ioctl(control, 14, Resident(view, 0, config['resident_pages']), False)
root = a10.mount(f'/dev/idax{view}', 'p11-fault')
command = [config['probe'], str(root), str(view), config['mode'], str(config['interval'])]
if config['mode'] == 'bio':
    command.append('/sys/block/vdb/make-it-fail')
result = subprocess.run(command, capture_output=True, text=True)
# The injection stack is part of the evidence even if the oracle fails.
print(result.stderr, end='', flush=True)
print(result.stdout, end='', flush=True)
result.check_returncode()
rows = [json.loads(line) for line in result.stdout.splitlines()]
fault = next(row for row in rows if row['test'] == 'writeback_fault')
assert fault['writeback_stack'] and fault['result'] == -1 and fault['dirty_after'] > 0
expected = 'writeback_alloc_retry' if config['mode'] == 'alloc' else 'writeback_bio_error_sticky'
assert any(row['test'] == expected and row['verified'] for row in rows)
status = a10.status(control, view)
assert status['error'] == (0 if config['mode'] == 'alloc' else -5)
report = dict(result='PASS', mode=config['mode'],
    interval=config['interval'], expected_terminal_io_error=config['mode'] == 'bio',
    rows=rows, upper_status=status)
Path('/run/fault-results/fault-report.json').write_text(json.dumps(report) + '\n')
print('P11_FAULT_REPORT', json.dumps(report), flush=True)
# The shell powers off immediately; a terminal-EIO upper cannot checkpoint.
