#!/usr/bin/env python3
"""Persistent guest workload for native checkpoint and deployment experiments."""
import ctypes as C
import fcntl
import json
import mmap
import os
from pathlib import Path
import resource
import subprocess
import sys
import time

sys.path[:0] = [os.environ.get('IDAX_GUEST_SCRIPTS','/host/performance/scripts'), '/host/benchmarks/support']
from control_channel import guest_channel
from native_e2_guest import install, layout, memmap, status, retired_memmap, ranges, dump_ranges
import checkpoint_guest_metrics
from lightweight_diagnostics_guest import checkpoint_functions

ROOT = Path('/mnt/native-checkpoint')
SOURCE = 'repo/src/language-js/needs-parens.js'


def timed(action):
    start = time.perf_counter_ns()
    result = action()
    return result, time.perf_counter_ns() - start


def report_free(req):
    started=time.perf_counter_ns()
    parameter=Path('/sys/module/page_reporting/parameters/checkpoint_flush')
    if not parameter.exists():return dict(active=False,elapsed_ns=time.perf_counter_ns()-started)
    order=Path('/sys/module/page_reporting/parameters/page_reporting_order').read_text().strip()
    rejected=[]
    if req.get('validate'):
        for value in ('0','2','-1','4294967296'):
            try:parameter.write_text(value)
            except OSError as error:
                assert error.errno in (22,34),error
                rejected.append(value)
            else:raise AssertionError('invalid reporting flush accepted')
    try:parameter.write_text('1')
    except OSError as error:
        if error.errno==19:return dict(active=False,elapsed_ns=time.perf_counter_ns()-started)
        raise
    assert Path('/sys/module/page_reporting/parameters/page_reporting_order').read_text().strip()==order
    return dict(active=True,order=int(order),rejected=rejected,passes=int(parameter.with_name('checkpoint_flush_passes').read_text()),
                elapsed_ns=time.perf_counter_ns()-started)


def handoff_profile():
    import struct
    with open('/dev/idax-control','rb') as control:
        data = bytearray(64)
        fcntl.ioctl(control,0x8040492c,data,True)
    return dict(zip(('scanned','kept_shared','pinned','register_ns','unmap_ns',
        'invalidate_ns','insert_ns','total_ns'),struct.unpack('=8Q',data)))


def retire_trace_start():
    tracing=Path('/sys/kernel/debug/tracing')
    instance=tracing/'instances/idax-retire'
    instance.mkdir()
    available={line.split()[0] for line in (tracing/'available_filter_functions').read_text().splitlines()}
    functions=[name for name in ('memunmap_pages','wait_for_completion','synchronize_rcu','synchronize_rcu_expedited') if name in available]
    if 'memunmap_pages' not in functions:raise RuntimeError('memunmap_pages is unavailable for tracing')
    (instance/'trace_clock').write_text('mono')
    (instance/'buffer_size_kb').write_text('8192')
    (instance/'set_ftrace_filter').write_text('\n'.join(functions))
    (instance/'current_tracer').write_text('function_graph')
    (instance/'options/funcgraph-tail').write_text('1')
    (instance/'tracing_on').write_text('1')
    return instance


def scan_layout(path, resident, minimum=128 << 10, legacy=False):
    if not path.is_file() or path.stat().st_size < minimum:
        return None
    if resident and status(path)['private_pages'] == 0:
        return None
    result = layout(path)
    if resident and not legacy:
        ordinary = dump_ranges(path, 1)
        result['extents'] = [dict(logical=begin, physical=e['physical']+begin-e['logical'], length=end-begin)
            for e in result['extents'] for r in ordinary
            for begin,end in [(max(e['logical'],r['logical']),
                min(e['logical']+e['length'],r['logical']+r['length']))] if begin < end]
    return result


def main():
    ROOT.mkdir(exist_ok=True)
    mount_options = os.environ.get('IDAX_NATIVE_MOUNT','noatime')
    subprocess.run(['mount', '-t', 'ext4', '-o', mount_options, '/dev/vdb', str(ROOT)], check=True)
    # Complete the common mount transaction before measuring first file access;
    # no workload file is read here. Subsequent workflow writes are not presynced.
    mount_fd = os.open(ROOT, os.O_RDONLY)
    try:
        if C.CDLL(None,use_errno=True).syncfs(mount_fd):
            raise OSError(C.get_errno(), 'initial syncfs')
    finally:
        os.close(mount_fd)
    os.sched_setaffinity(0, {0})
    channel = guest_channel()
    native = Path('/dev/idax-control').exists()
    channel.send('READY', dict(kernel=os.uname().release,kernel_build=os.uname().version,
        native=native, mount_options=mount_options,
        reporting=Path('/sys/bus/virtio/drivers/virtio_balloon').exists()))
    held = {}
    native_files = set()
    pin = None
    profiling = False
    handoff_tracing = False
    mapping_commands = None
    agent_commands = None
    cpu_profile = None
    while True:
        req = channel.receive('COMMAND')
        op = req['operation']
        path = ROOT / req.get('file', SOURCE)
        if op in ('catalog-load','catalog-query'):
            from catalog_wire import MAX_WIRE
            if type(req.get('binary_bytes')) is not int or not 0 < req['binary_bytes'] <= MAX_WIRE:
                raise ValueError('catalog payload bound')
            req['payload']=channel.receive('CATALOG',max_binary_bytes=MAX_WIRE)
            if len(req['payload'])!=req['binary_bytes']:raise ValueError('catalog payload length')
        if op == 'read-reuse-probe':
            from read_reuse_probe import command
            result = command(ROOT, req)
        elif op == 'cpu-profile':
            if req['enabled']:
                from cpu_profile import CPUProfile
                cpu_profile = CPUProfile('/run/idax-cpu-profile',hardware_counters=req.get('hardware_counters',False))
                result = dict(started=True)
            else:
                result = cpu_profile.close()
                cpu_profile = None
        elif op.startswith('trajectory-'):
            import checkpoint_workload_guest
            result = (checkpoint_workload_guest.verify(ROOT,req['step']) if op=='trajectory-verify'
                else checkpoint_workload_guest.command(ROOT,req,native))
        elif op=='catalog-report-free':
            result=report_free(req)
        elif op.startswith('catalog-'):
            import demand_catalog_guest
            if req.get('checkpoint_diagnostic'):
                result = checkpoint_guest_metrics.measure(demand_catalog_guest,ROOT,req)
            else:result = demand_catalog_guest.command(ROOT, req)
        elif op.startswith('agent-'):
            if agent_commands is None:
                import sparse_agent_guest as agent_commands
            result = agent_commands.command(ROOT, req, native)
        elif op.startswith('mapping-'):
            if mapping_commands is None:
                import native_mapping_guest as mapping_commands
            result = mapping_commands.command(ROOT, req, native)
        elif op in ('freeze', 'thaw', 'thaw-if-frozen'):
            fd = os.open(ROOT, os.O_RDONLY)
            try:
                try:_, ns = timed(lambda: fcntl.ioctl(fd, 0xc0045877 if op == 'freeze' else 0xc0045878, 0))
                except OSError as error:
                    if op!='thaw-if-frozen' or error.errno!=22:raise
                    ns=0
            finally:
                os.close(fd)
            result = dict(elapsed_ns=ns)
        elif op == 'layouts':
            names = req['files']
            if names == ['*']:
                names = [str(p.relative_to(ROOT)) for p in ROOT.rglob('*') if p.is_file()]
            result = {}
            for name in names:
                value = scan_layout(ROOT / name, req.get('resident', False), req.get('minimum', 128 << 10), req.get('legacy',False))
                if value:
                    result[name] = value
        elif op == 'install-many':
            native_files.update(r['file'] for r in req['files'])
            before = handoff_profile() if profiling else None
            registration = memmap() if profiling else None
            result = {r['file']: install(ROOT / r['file'], r['extents'], req.get('handoff', False))
                for r in req['files']}
            if before:
                result['_kernel_profile'] = {k:v-before[k] for k,v in handoff_profile().items()}
                after_registration = memmap()
                result['_device_registration'] = {k:after_registration[k]-registration[k]
                    for k in ('registrations','registration_ns')}
        elif op == 'ranges':
            result = ranges(path)
        elif op == 'hot-ranges':
            result = [e for name in sorted(native_files) if (ROOT/name).exists()
                for e in dump_ranges(ROOT/name, 2)]
        elif op == 'profile':
            profiling = req['enabled']
            Path('/sys/module/native_cache/parameters/profile').write_text('Y' if profiling else 'N')
            if profiling:handoff_tracing=req.get('handoff_trace',False)
            result = dict(enabled=profiling)
            if handoff_tracing:result['functions']=checkpoint_functions(profiling)
            if not profiling:handoff_tracing=False
        elif op == 'trace-freeze':
            tracing = Path('/sys/kernel/debug/tracing')
            (tracing/'tracing_on').write_text('0')
            if req['enabled']:
                (tracing/'current_tracer').write_text('function_graph')
                (tracing/'options/funcgraph-tail').write_text('1')
                (tracing/'set_ftrace_pid').write_text(str(os.getpid()))
                (tracing/'set_graph_function').write_text('percpu_down_write\next4_freeze\nsync_filesystem')
                (tracing/'trace').write_text('')
                (tracing/'tracing_on').write_text('1')
                result = dict(enabled=True)
            else:
                result = dict(trace=(tracing/'trace').read_text())
                (tracing/'current_tracer').write_text('nop')
                (tracing/'set_ftrace_pid').write_text('')
                (tracing/'set_graph_function').write_text('')
        elif op == 'read-edit':
            start = time.perf_counter_ns()
            before = resource.getrusage(resource.RUSAGE_SELF)
            content, read_ns = timed(path.read_bytes)
            if req.get('edit') == 1:
                old = b'parent.type !== "TSArrayType"'
                new = old + b' &&\n        parent.type !== "TSIndexedAccessType"'
                assert old in content
                content = content.replace(old, new)
            elif req.get('edit') == 2:
                content += b'\n// native generation two\n'
            fd = os.open(path, os.O_RDWR)
            try:
                def write():
                    assert os.pwrite(fd, content, 0) == len(content)
                    os.ftruncate(fd, len(content))
                _, write_ns = timed(write)
                revisit, revisit_ns = timed(lambda: os.pread(fd, len(content), 0))
                _, sync_ns = timed(lambda: os.fsync(fd)) if req.get('sync', True) else (None, 0)
            finally:
                os.close(fd)
            end = time.perf_counter_ns()
            assert revisit == content
            after = resource.getrusage(resource.RUSAGE_SELF)
            result = dict(elapsed_ns=end-start, read_ns=read_ns, write_ns=write_ns,
                revisit_ns=revisit_ns, sync_ns=sync_ns, bytes=len(content),
                minor_faults=after.ru_minflt-before.ru_minflt, major_faults=after.ru_majflt-before.ru_majflt)
        elif op == 'read':
            fd = os.open(path, os.O_RDONLY)
            cold=None
            if req.get('verify_cold'):
                from native_e2_guest import cold_residency
                cold=cold_residency(fd)
            before = resource.getrusage(resource.RUSAGE_SELF)
            try:
                if req.get('mmap'):
                    if str(path) not in held:
                        held[str(path)] = mmap.mmap(fd, 0, access=mmap.ACCESS_COPY)
                    view = held[str(path)]
                    _, ns = timed(lambda: sum(view[i] for i in range(0, len(view), 4096)))
                else:
                    def read_all():
                        for o in range(0, path.stat().st_size, 1 << 20):
                            os.pread(fd, 1 << 20, o)
                    _, ns = timed(read_all)
            finally:
                os.close(fd)
            after = resource.getrusage(resource.RUSAGE_SELF)
            result = dict(cold=cold,elapsed_ns=ns, minor_faults=after.ru_minflt-before.ru_minflt,
                major_faults=after.ru_majflt-before.ru_majflt, cache=status(path) if native else None)
        elif op == 'write':
            fd = os.open(path, os.O_RDWR)
            data = bytes([req['byte']]) * min(req['bytes'], 1 << 20)
            start = time.perf_counter_ns()
            try:
                for offset in range(0, req['bytes'], len(data)):
                    assert os.pwrite(fd, data[:min(len(data), req['bytes']-offset)], offset) == min(len(data), req['bytes']-offset)
                write_ns = time.perf_counter_ns() - start
                _, sync_ns = timed(lambda: os.fsync(fd)) if req.get('sync', False) else (None, 0)
            finally:
                os.close(fd)
            result = dict(write_ns=write_ns, sync_ns=sync_ns, elapsed_ns=time.perf_counter_ns()-start)
        elif op == 'verify':
            size = path.stat().st_size
            with path.open('rb') as stream:
                for offset in range(0, size, 1 << 20):
                    data = stream.read(1 << 20)
                    changed = max(0, min(len(data), req.get('changed', 0)-offset))
                    expected = bytes([req.get('byte', 81)]) * changed + b'Q' * (len(data)-changed)
                    assert data == expected
                    if str(path) in held:
                        assert held[str(path)][offset:offset+len(data)] == expected
            result = dict(verified_bytes=size)
        elif op == 'pin':
            assert pin is None
            fd = os.open(path,os.O_RDWR)
            view = mmap.mmap(fd,4096,flags=mmap.MAP_SHARED,prot=mmap.PROT_READ | mmap.PROT_WRITE)
            read_fd,write_fd = os.pipe()
            class IOV(C.Structure):
                _fields_ = [('base',C.c_void_p),('length',C.c_size_t)]
            iov = IOV(C.addressof(C.c_char.from_buffer(view)),4096)
            libc = C.CDLL(None,use_errno=True)
            libc.vmsplice.restype = C.c_ssize_t
            assert libc.vmsplice(write_fd,C.byref(iov),1,0) == 4096
            pin = dict(fd=fd,view=view,read=read_fd,write=write_fd,path=path)
            result = dict(pinned_bytes=4096)
        elif op == 'unpin':
            assert pin is not None
            pin['view'][17] = 83
            os.fsync(pin['fd'])
            expected = b'R'*17+b'S'+b'R'*(4096-18)
            assert os.pread(pin['fd'],4096,0) == expected
            assert os.read(pin['read'],4096) == expected
            for key in ('fd','read','write'):
                os.close(pin[key])
            pin['view'].close()
            pin = None
            result = dict(pinned_write_visible=True,fsync_complete=True)
        elif op == 'content':
            result = dict(content=path.read_text())
        elif op == 'fsync':
            fd = os.open(path, os.O_RDWR)
            try:
                _, ns = timed(lambda: os.fsync(fd))
            finally:
                os.close(fd)
            result = dict(elapsed_ns=ns)
        elif op == 'tools':
            rows, outputs = [], []
            from prepare import environment
            tools = Path(req['tools'])
            env = environment(ROOT / 'repo', 0, tools)
            started = time.perf_counter_ns()
            for step in req['steps']:
                begin = time.perf_counter_ns()
                p = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c',
                    step['command'].replace('@TOOLS@', str(tools))], cwd=ROOT/'repo',
                    env=env, capture_output=True, check=True)
                rows.append(dict(name=step['name'], elapsed_ns=time.perf_counter_ns()-begin,
                    stdout_bytes=len(p.stdout)))
                outputs.append(dict(name=step['name'], stdout=p.stdout.decode(), stderr=p.stderr.decode()))
            result = dict(steps=rows, outputs=outputs, elapsed_ns=time.perf_counter_ns()-started,
                command_ns=sum(r['elapsed_ns'] for r in rows))
        elif op == 'observe':
            tasks = [p for p in Path('/proc').iterdir() if p.name.isdigit()]
            workers = []
            for task in tasks:
                try:
                    name = (task/'comm').read_text().strip()
                except FileNotFoundError:
                    continue
                if name.startswith(('kworker','idax-native')):
                    workers.append(name)
            result = dict(memmap=memmap() if native else None,
                cache=status(path) if native else None, meminfo=Path('/proc/meminfo').read_text(),
                reporting_order=Path('/sys/module/page_reporting/parameters/page_reporting_order').read_text().strip(),
                tasks=len(tasks),workers=workers)
        elif op == 'unmount-host':
            if native:
                import catalog_query
                if catalog_query.NATIVE is None:catalog_query.initialize_native()
            os.chdir('/')
            os.sync()
            mounted=any(line.split()[4]=='/host' for line in Path('/proc/self/mountinfo').read_text().splitlines())
            if mounted:subprocess.run(['umount', '/host'], check=True)
            result = dict(unmounted=True,already_unmounted=not mounted)
        elif op == 'stop':
            retire_trace=retire_trace_start() if native and req.get('retire_trace',False) else None
            if mapping_commands:
                mapping_commands.close_all()
            for view in held.values():
                view.close()
            held.clear()
            subprocess.run(['umount', str(ROOT)], check=True)
            drain=req.get('drain_sources',True)
            result = dict(memmap=(retired_memmap(req.get('retire_timeout',10),req.get('retire_diagnostic',False))
                if drain else memmap()) if native else None,drain_sources=drain)
            if native and req.get('native_stats'):
                if mapping_commands is None:
                    import native_mapping_guest as mapping_commands
                result['mapping'] = mapping_commands.counters()
            if retire_trace:
                (retire_trace/'tracing_on').write_text('0')
                result['retire_trace']=(retire_trace/'trace').read_text()
                retire_trace.rmdir()
            channel.send('RESULT', result)
            print('CMP_GUEST_PASS', flush=True)
            return
        else:
            raise ValueError(op)
        channel.send('RESULT', result)


if __name__ == '__main__':
    main()
