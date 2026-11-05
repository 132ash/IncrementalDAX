"""Run the A14 lifecycle and filesystem suite with P05/P06/P07 probes."""
import importlib.util
import subprocess
import os
import mmap
import sys
from pathlib import Path
sys.path.insert(0, '/host/tests/guest/shared')
sys.path.insert(0, '/host/tests/functional')
spec = importlib.util.spec_from_file_location('a14_guest', '/host/tests/guest/filesystem/guest_test.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
def original_stress(root):
    for seed in (321, 1024, 2026, 90210, 98765):
        print(f'A11_FSX seed={seed} operations=20000', flush=True)
        subprocess.run(['/opt/xfstests/ltp/fsx', '-N', '20000', '-S', str(seed),
                        str(root / f'fsx-{seed}')], check=True, timeout=600)
    directory = root / 'fsstress'
    directory.mkdir()
    print('A11_FSSTRESS workers=8 operations=4000', flush=True)
    subprocess.run(['/opt/xfstests/ltp/fsstress', '-d', str(directory), '-n', '4000',
                    '-p', '8', '-s', '321'], check=True, timeout=600)
original_ioctl = suite.ioctl
def ioctl(control, command, value, *args, **kwargs):
    if command == 14:
        value.capacity = 32768
    return original_ioctl(control, command, value, *args, **kwargs)
suite.ioctl = ioctl
# Dump blocked tasks only when requested from the host during a long probe.
import threading, time
params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
def watchdog():
    signal = Path('/host') / params['idax.run'] / 'dump-tasks'
    while True:
        if signal.exists():
            Path('/proc/sysrq-trigger').write_text('w')
        time.sleep(10)
threading.Thread(target=watchdog, daemon=True).start()
original_command = suite.command
original_check_read_runs = suite.check_read_runs
prepared = set()


def check_read_runs(fd, expected):
    original_check_read_runs(fd, expected)
    subprocess.run(['/host/build/p16-fault-around', str(fd)], pass_fds=(fd,),
                   check=True, timeout=60)


def transient_mmaps(root):
    # Empty mapping records must release their last inode refs before freeze.
    for index in range(32):
        path = root / f'p07-transient-{index}'
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.ftruncate(fd, 4096)
        with mmap.mmap(fd, 4096, flags=mmap.MAP_SHARED,
                       prot=mmap.PROT_READ | mmap.PROT_WRITE) as mapped:
            mapped[17] = index
        os.unlink(path)
        os.close(fd)
    print('P07_TRANSIENT_MMAP_READY', flush=True)


def command(control, number, view, generation, **kw):
    if number == 6 and generation not in prepared:
        prepared.add(generation)
        transient_mmaps(Path(os.readlink(f"/proc/self/fd/{kw['fd']}")).parents[1])
    return original_command(control, number, view, generation, **kw)


def stress(root):
    from ready_guest import check
    check(suite)
    subprocess.run(['/host/build/p06-shared-correctness', str(root)], check=True, timeout=60)
    subprocess.run(['/host/build/p05-hot-correctness', str(root), 'trace'], check=True, timeout=60)
    subprocess.run(['/host/build/p07-functional-correctness', str(root), '24000'], check=True, timeout=600)
    subprocess.run(['/host/build/p08-semantics', str(root)], check=True, timeout=600)
    original_stress(root)


suite.command = command
suite.check_read_runs = check_read_runs
suite.a11.filesystem_stress = stress
suite.main()
