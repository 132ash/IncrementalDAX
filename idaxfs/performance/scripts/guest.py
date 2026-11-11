#!/usr/bin/env python3
"""Identical agent file commands with filesystem-specific checkpoint handshakes."""
import ctypes as C
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import time

sys.path.insert(0, '/host/benchmarks/support')
from control_channel import guest_channel
from guest_api import a10
from guest_test import create, destroy, ioctl
sys.path.insert(0, '/host/performance/scripts')
from prepare import environment


def load_seal():
    spec = importlib.util.spec_from_file_location('agent_seal', '/host/tests/guest/seal/guest_test.py')
    seal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seal)
    return seal


def run_steps(steps, checkout, tools, env):
    rows, outputs = [], []
    start = time.perf_counter_ns()
    for step in steps:
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        began = time.perf_counter_ns()
        result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c',
            step['command'].replace('@TOOLS@', str(tools))], cwd=checkout, env=env,
            capture_output=True, timeout=180)
        elapsed = (time.perf_counter_ns() - began) / 1e6
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        if result.returncode:
            raise RuntimeError((step['name'], result.returncode, result.stderr.decode()))
        rows.append(dict(name=step['name'], category=step['category'], milliseconds=elapsed,
            stdout_bytes=len(result.stdout), stderr_bytes=len(result.stderr),
            cpu_ms=1000 * (after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime),
            minor_faults=after.ru_minflt - before.ru_minflt, major_faults=after.ru_majflt - before.ru_majflt))
        outputs.append(dict(name=step['name'], stdout=result.stdout.decode(), stderr=result.stderr.decode()))
    return dict(steps=rows, command_ms=sum(row['milliseconds'] for row in rows),
                elapsed_ms=(time.perf_counter_ns() - start) / 1e6), outputs


def memory_state(control=None):
    def fields(path):
        result = {}
        for line in Path(path).read_text().splitlines():
            if ':' in line and line.endswith(' kB'):
                name, value = line.split(':', 1)
                result[name] = int(value.split()[0]) * 1024
        return result
    result = dict(meminfo=fields('/proc/meminfo'), agent_process=fields('/proc/self/smaps_rollup'),
                  agent_peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
    if control is not None:
        class Memmap(C.Structure):
            _fields_ = [(name, C.c_uint64) for name in ('capacity', 'registered_pages',
                'page_sizeof', 'metadata_bytes', 'regions', 'registration_ns')]
        stats = Memmap()
        data = bytearray(C.sizeof(stats))
        try:
            fcntl.ioctl(control, (2 << 30) | (len(data) << 16) | (ord('I') << 8) | 40, data)
            C.memmove(C.addressof(stats), bytes(data), len(data))
            result['device_memmap'] = {name: getattr(stats, name) for name, _ in stats._fields_}
        except OSError as error:
            import errno
            if error.errno != errno.ENOTTY:
                raise
            result['device_memmap'] = None
    return result


def main():
    channel = guest_channel()
    params = dict(value.split('=', 1) for value in Path('/proc/cmdline').read_text().split() if '=' in value)
    work = Path('/host') / params['idax.run']
    config = json.loads((work / 'config.json').read_text())
    inputs = Path(config['inputs'])
    spec = json.loads((inputs / 'workload.json').read_text())
    oracle = json.loads((inputs / 'expected' / f'{config["worker"]}.json').read_text())
    tools = Path('/run/agent-tools')
    shutil.copytree(inputs / 'tools', tools)
    os.sched_setaffinity(0, {0})
    dax = config['system'] == 'idax'
    control = view = None
    if dax:
        seal = load_seal()
        control = os.open('/dev/idax-control', os.O_RDWR)
        view = create(control, json.loads((work / 'table.json').read_text()))
        a10.attach(control, view, '/dev/vdb')
        ioctl(control, 14, seal.Resident(view, 0, spec['filesystem_bytes'] // 4096), False)
        seal.attach(control, view, json.loads((work / 'pool.json').read_text()))
    root = a10.mount(f'/dev/idax{view}' if dax else '/dev/vdb', 'agent-files', reference=not dax)
    checkout = root / 'repo'
    env = environment(checkout, config['worker'], tools)
    # The normal background writeback setting is retained on both arms.
    def observed(value):
        if config.get('observe_memory'):
            value['guest_memory'] = memory_state(control)
        return value
    channel.send('READY', observed(dict(kernel=os.uname().release, background_writeback=(
        Path('/sys/module/upper/parameters/background_enabled').read_text().strip() if dax else None))))
    channel.receive('BROWSE')
    browse, outputs = run_steps(spec['browse'], checkout, tools, env)
    if outputs != oracle['browse']:
        raise RuntimeError('repository browsing output mismatch')
    channel.send('BROWSED', observed(browse))
    for number, turn in enumerate(spec['turns'], 1):
        generation = number + 1
        channel.receive('TURN')
        workload, outputs = run_steps(turn['steps'], checkout, tools, env)
        if outputs != oracle['turns'][number - 1]['outputs']:
            raise RuntimeError(f'command output mismatch in turn {number}')
        channel.send('WORKLOAD', observed(workload))
        channel.receive('CUT')
        fd = os.open(checkout / spec['source'], os.O_RDONLY)
        requested = time.perf_counter_ns()
        if dax:
            class Change(C.Structure):
                _fields_ = [('logical', C.c_uint64), ('offset', C.c_uint64)]
            class Range(C.Structure):
                _fields_ = [('extent', seal.Extent), ('physical', C.c_uint64)]
            prepared = seal.command(control, 26, view, generation, fd=fd)
            changes = (Change * prepared.count)()
            seal.command(control, 28, view, generation, entries=C.addressof(changes), count=prepared.count)
            channel.send('PREPARED', dict(pages=[p.logical for p in changes],
                dirty=[p.logical for p in changes if p.offset], count=prepared.count,
                prepare_ms=(time.perf_counter_ns() - requested) / 1e6))
            frame = channel.receive('RESERVED')
            ranges = (Range * len(frame['ranges']))(*[Range(seal.Extent(*row[:5]), row[5]) for row in frame['ranges']])
            seal.command(control, 20, view, generation, entries=C.addressof(ranges), count=len(ranges),
                scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
            seal.command(control, 7, view, generation)
            channel.send('DETACHED', {})
            installed = channel.receive('INSTALL')
            fresh = os.open('/dev/vdb', os.O_RDWR)
            try:
                seal.command(control, 21, view, generation, fd=fresh, count=prepared.count,
                    scanned_inodes=frame['revision'], sealed_layer=frame['layer'])
            finally:
                os.close(fresh)
            seal.attach(control, view, installed['next_pool'])
            seal.command(control, 10, view, generation)
        else:
            fcntl.ioctl(fd, 0xc0045877, 0)  # FIFREEZE
            channel.send('PREPARED', dict(prepare_ms=(time.perf_counter_ns() - requested) / 1e6))
            channel.receive('INSTALL')
            fcntl.ioctl(fd, 0xc0045878, 0)  # FITHAW
        channel.send('RESUMED', dict(pause_ms=(time.perf_counter_ns() - requested) / 1e6))
        revisit, readback = run_steps([dict(name='revisit', category='read', command=turn['revisit'])], checkout, tools, env)
        expected_path = spec['source'] if number == 1 else spec['example']
        expected = (inputs / 'expected' / oracle['turns'][number - 1]['contents'][expected_path]).read_bytes()
        if readback[0]['stdout'].encode() != expected:
            raise RuntimeError('first read after resume returned different content')
        channel.send('REVISIT', revisit)
        channel.receive('DURABLE')
        if dax:
            seal.command(control, 27, view, generation)
        os.close(fd)
        channel.send('COMPLETED', dict(generation=generation))
        channel.receive('VERIFY')
        for relative, filename in oracle['turns'][number - 1]['contents'].items():
            if (checkout / relative).read_bytes() != (inputs / 'expected' / filename).read_bytes():
                raise RuntimeError(f'file content mismatch: {relative}')
        if (checkout / (spec['example'] + '.tmp')).exists():
            raise RuntimeError('atomic save left a temporary file')
        channel.send('FINISHED', observed(dict(generation=generation, content='PASS')))
    channel.receive('STOP')
    subprocess.run(['umount', str(root)], check=True)
    if dax:
        destroy(control, view)
        os.close(control)
    channel.send('DRAINED', {})
    channel.close()


if __name__ == '__main__':
    main()
