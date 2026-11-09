"""Opt-in write-only measurements; all collection finishes before checkpoint."""
from collections import Counter
import ctypes as C
import errno
import fcntl
import json
import mmap
import os
from pathlib import Path
import resource
import subprocess
import struct
import time

from diagnostics import profile_symbols


def host_boundary(vm, channel, value, backend_pid, pool=None, binding=None):
    def counters(pid):
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        ticks = os.sysconf('SC_CLK_TCK')
        result = dict(minor_faults=int(fields[7]), major_faults=int(fields[9]),
                    user_ms=int(fields[11])*1000/ticks, system_ms=int(fields[12])*1000/ticks,
                    rss_bytes=int(fields[21])*os.sysconf('SC_PAGE_SIZE'))
        switches = dict(voluntary_ctxt_switches=0, nonvoluntary_ctxt_switches=0)
        for task in Path(f'/proc/{pid}/task').iterdir():
            try:
                status = dict(line.split(':', 1) for line in (task/'status').read_text().splitlines())
            except FileNotFoundError:
                continue
            for key in switches:
                switches[key] += int(status[key])
        return result | switches
    names = ('exits', 'pf_taken', 'pf_fixed', 'pf_guest', 'mmio_exits',
             'insn_emulation', 'remote_tlb_flush')
    values = subprocess.check_output(['sudo', '-n', 'cat',
        *(f'/sys/kernel/debug/kvm/{name}' for name in names)], text=True).split()
    observation = dict(qemu=counters(vm.process.pid), backend=counters(backend_pid),
                       kvm=dict(zip(names, map(int, values))))
    if pool is not None:
        observation['pool'] = dict(resident_bytes=os.fstat(pool.fd).st_blocks*512)
    if value['phase'] == 'prepare':
        started_cpu = time.process_time_ns()
        mode = value['mode']
        result = pool.prepare(vm.qmp, binding, value['ranges'],
            target={'pool-host': 'host', 'pool-qemu': 'qemu', 'pool-range': 'guest',
                    'pool-huge': 'qemu'}[mode], huge=mode == 'pool-huge')
        result['before'] = observation
        result['controller_cpu_ms'] = (time.process_time_ns()-started_cpu)/1e6
        channel.send('write-prepare.json', result)
        return
    channel.send('write-' + value['phase'] + '.json', observation)


def block_stats():
    return [int(v) for v in Path('/sys/block/vdb/stat').read_text().split()]


class WriteDiagnostic:
    def __init__(self, work, options, fd, mapping, size, dax, channel, control=None, view=None):
        self.work, self.options = work, options
        self.fd, self.mapping, self.size = fd, mapping, size
        self.dax = dax
        self.channel = channel
        self.control, self.view = control, view
        self.latencies = []
        self.original = os.pwrite
        self.lib = None
        self.background = None

    def transition_stats(self):
        if not self.dax or self.control is None:
            return None
        data = bytearray(104)
        struct.pack_into('=I', data, 0, self.view)
        try:
            fcntl.ioctl(self.control, (3<<30)|(104<<16)|(ord('I')<<8)|34, data, True)
        except OSError as error:
            if error.errno == errno.ENOTTY:
                return None
            raise
        names = ('pending','consumed','cancelled','prepare_failures','fill_retries',
                 'unprepared','old_bytes','index_converted','index_fallback',
                 'registry_ready','registry_fallback','commit_calls')
        return dict(zip(names, struct.unpack_from('=12Q', data, 8)))

    def prepare(self):
        mode = self.options['variant']
        mapping_mode = mode
        if mode.startswith('pool-huge-'):
            mode = 'pool-huge'
        self.pool_prefault = None
        if mode in ('pool-host', 'pool-qemu', 'pool-range', 'pool-huge'):
            prepare_cpu = time.thread_time_ns()
            started = time.perf_counter_ns()
            request = bytearray(32+256*56)
            struct.pack_into('=QQIIII', request, 0, 0, self.size, 0, 0, 256, 0)
            fcntl.ioctl(self.fd, 0xc020660b, request, True)
            count = struct.unpack_from('=I', request, 20)[0]
            assert 0 < count <= 256
            extents = [struct.unpack_from('=QQQQQIIII', request, 32+i*56) for i in range(count)]
            assert extents[-1][5] & 1 and sum(e[2] for e in extents) == self.size
            binding = json.loads((self.work/'pool1.json').read_text())
            before = bytearray(120)
            struct.pack_into('=I', before, 0, self.view)
            stats_ioctl = (3 << 30) | (120 << 16) | (ord('I') << 8) | 16
            fcntl.ioctl(self.control, stats_ioctl, before, True)
            self.channel.send('CMP_WRITE_BOUNDARY', dict(phase='prepare', mode=mode,
                ranges=[[e[1],e[2]] for e in extents]))
            host = self.channel.receive('write-prepare.json')
            guest = []
            if mode in ('pool-range', 'pool-huge'):
                for batch in host['batches']:
                    for r in batch['ranges']:
                        data = bytearray(struct.pack('=II6Q', self.view, 0, binding['index'],
                            binding['generation'], r['offset'], r['length'], 0, 0))
                        fcntl.ioctl(self.control, (3<<30)|(56<<16)|(ord('I')<<8)|32, data, True)
                        fields = struct.unpack('=II6Q', data)
                        guest.append(dict(offset=r['offset'], length=r['length'],
                            prepared_pages=fields[-2], elapsed_ms=fields[-1]/1e6))
            after = bytearray(120)
            struct.pack_into('=I', after, 0, self.view)
            fcntl.ioctl(self.control, stats_ioctl, after, True)
            assert struct.unpack_from('=Q', before, 32) == struct.unpack_from('=Q', after, 32)
            self.pool_prefault = dict(bytes=self.size, extents=count, host=host, guest=guest,
                elapsed_ms=(time.perf_counter_ns()-started)/1e6, private_pages_unchanged=True,
                thread_cpu_ms=(time.thread_time_ns()-prepare_cpu)/1e6,
                metadata_before_bytes=sum(struct.unpack_from('=2Q', before, 104)),
                metadata_after_bytes=sum(struct.unpack_from('=2Q', after, 104)))
        if mode.startswith('pool-prefault'):
            started = time.perf_counter_ns()
            # FIEMAP gives the benchmark file's logical device ranges. Touch only
            # its unused slots in the fresh pool; filesystem metadata stays live.
            capacity = 256
            request = bytearray(32 + capacity * 56)
            struct.pack_into('=QQIIII', request, 0, 0, self.size, 0, 0, capacity, 0)
            fcntl.ioctl(self.fd, 0xc020660b, request, True)
            count = struct.unpack_from('=I', request, 20)[0]
            assert 0 < count <= capacity
            extents = [struct.unpack_from('=QQQQQIIII', request, 32+i*56) for i in range(count)]
            assert extents[-1][5] & 1  # FIEMAP_EXTENT_LAST
            assert sum(e[2] for e in extents) == self.size
            binding = json.loads((self.work/'pool1.json').read_text())
            device = next(p for p in Path('/sys/bus/pci/devices').iterdir()
                          if (p/'vendor').read_text().strip() == '0x1b36'
                          and (p/'device').read_text().strip() == '0x0015')
            base = int((device/'resource').read_text().splitlines()[2].split()[0], 16)
            mem = os.open('/dev/mem', os.O_RDWR)
            try:
                for logical, physical, length, *_ in extents:
                    assert physical % 4096 == length % 4096 == 0
                    assert physical + length <= binding['length']
                    with mmap.mmap(mem, length, offset=base+binding['offset']+physical) as region:
                        for offset in range(0, length, 4096): region[offset] = 0
            finally:
                os.close(mem)
            self.pool_prefault = dict(bytes=self.size, extents=count,
                elapsed_ms=(time.perf_counter_ns()-started)/1e6)
        if mode == 'background-off' and self.dax:
            self.background = Path('/sys/module/upper/parameters/background_enabled')
            self.previous_background = self.background.read_text()
            self.background.write_text('0')
        if mode == 'hot':
            started = time.perf_counter_ns()
            for offset in range(0, self.size, 4096):
                assert self.original(self.fd, b'Q' * 4096, offset) == 4096
            os.fsync(self.fd)
            assert self.mapping.read() == b'Q' * self.size
            self.prewrite_ms = (time.perf_counter_ns() - started) / 1e6
        if mapping_mode.endswith('unmapped'):
            self.mapping.close()
        elif mapping_mode.endswith('empty-ptes'):
            libc = C.CDLL(None, use_errno=True)
            libc.madvise.argtypes = (C.c_void_p, C.c_size_t, C.c_int)
            assert libc.madvise(self.mapping.address, self.size, 4) == 0
        self.channel.send('CMP_WRITE_BOUNDARY', dict(phase='begin'))
        self.host_before = self.channel.receive('write-begin.json')
        if self.pool_prefault and 'host' in self.pool_prefault:
            first = self.pool_prefault['host']['before']
            self.pool_prefault['host_delta'] = {
                process: {key: value-first[process][key] for key,value in values.items()}
                for process,values in self.host_before.items()}

        if self.options.get('profile'):
            self.lib = C.CDLL('/host/build/p18-write-profile.so')
            self.lib.write_profile_stop.argtypes = [C.c_char_p]
            error = self.lib.write_profile_start()
            if error: raise OSError(-error, 'write profile start')
        if self.options.get('syscalls'):
            def measured(fd, value, offset):
                start = time.perf_counter_ns()
                result = self.original(fd, value, offset)
                self.latencies.append(time.perf_counter_ns() - start)
                return result
            os.pwrite = measured
        self.transition_before = self.transition_stats()
        self.block_before = block_stats()
        self.usage_before = resource.getrusage(resource.RUSAGE_SELF)
        self.cpu_before = time.thread_time_ns()
        self.probes = []
        self.event_counters = {}
        self.allocation_events = []
        if self.options.get('allocations'):
            assert not self.options.get('mechanism') and not self.options.get('profile')
            trace = Path('/sys/kernel/debug/tracing')
            (trace/'trace').write_text('')
            (trace/'options/stacktrace').write_text('1')
            for name in ('kmalloc','kmem_cache_alloc','mm_page_alloc'):
                event = trace/'events/kmem'/name
                (event/'filter').write_text(f'common_pid == {os.getpid()}')
                (event/'enable').write_text('1')
                self.allocation_events.append(event)
        if self.options.get('mechanism'):
            trace = Path('/sys/kernel/debug/tracing')
            counter_lib = C.CDLL('/host/build/p18-write-profile.so')
            counter_lib.write_count_open.argtypes = (C.c_uint64,)
            for name in ('kmem/kmalloc', 'kmem/kmem_cache_alloc', 'kmem/mm_page_alloc',
                         'tlb/tlb_flush'):
                identifier = trace/'events'/name/'id'
                if identifier.exists():
                    fd = counter_lib.write_count_open(int(identifier.read_text()))
                    if fd < 0:
                        raise OSError(-fd, name)
                    self.event_counters[name] = fd
            available = Path('/proc/kallsyms').read_text()
            for name in ('idax_upper_lock', 'cached_rw_general', 'idax_track_locked',
                         'mapping_replace_file_page', 'mapping_replace_file_pages',
                         'mapping_replace_file_page_from', 'replace_file_pages',
                         'idax_track_prepared', 'file_page_replace_begin',
                         'idax_pool_alloc', 'new_private', 'store_private',
                         '__dax_invalidate_entry', 'dax_insert_entry',
                         'dax_idax_transition', 'dax_idax_prepare',
                         'update_locked_source'):
                if not any(line.split()[-1] == name for line in available.splitlines()):
                    continue
                descriptor = os.open(trace/'kprobe_events', os.O_WRONLY)
                try:
                    os.write(descriptor, f'p:p19/{name} {name}\n'.encode())
                finally:
                    os.close(descriptor)
                (trace/f'events/p19/{name}/enable').write_text('1')
                self.probes.append(name)
            self.probe_before = self.probe_counts()
            for fd in self.event_counters.values():
                fcntl.ioctl(fd, 0x2400, 0)  # PERF_EVENT_IOC_ENABLE

    @staticmethod
    def probe_counts():
        return {fields[0].split('/')[-1]: int(fields[1]) for line in
                Path('/sys/kernel/debug/tracing/kprobe_profile').read_text().splitlines()
                if len(fields := line.split()) >= 2}

    def finish(self, generation, elapsed_ms):
        for event in self.allocation_events:
            (event/'enable').write_text('0')
        event_counts = {}
        for name, fd in self.event_counters.items():
            fcntl.ioctl(fd, 0x2401, 0)  # PERF_EVENT_IOC_DISABLE
            event_counts[name] = struct.unpack('=Q',os.read(fd,8))[0]
            os.close(fd)
        cpu = time.thread_time_ns() - self.cpu_before
        usage = resource.getrusage(resource.RUSAGE_SELF)
        os.pwrite = self.original
        result = dict(options=self.options, elapsed_ms=elapsed_ms, thread_cpu_ms=cpu/1e6,
                      prewrite_ms=getattr(self, 'prewrite_ms', 0), pool_prefault=self.pool_prefault)
        if event_counts:
            result['application_tracepoint_counts'] = event_counts
        if self.allocation_events:
            trace = Path('/sys/kernel/debug/tracing')
            (trace/'options/stacktrace').write_text('0')
            result['allocation_trace'] = (trace/'trace').read_text()
        if self.transition_before is not None:
            after = self.transition_stats()
            result['transition_before'] = self.transition_before
            result['transition_delta'] = {key: after[key]-value
                                          for key,value in self.transition_before.items()}
        result['usage'] = {key: getattr(usage, key) - getattr(self.usage_before, key)
                           for key in ('ru_utime', 'ru_stime', 'ru_minflt', 'ru_majflt',
                                       'ru_nvcsw', 'ru_nivcsw', 'ru_inblock', 'ru_oublock')}
        result['cpu_flags'] = next(line.partition(':')[2].strip() for line in
                                   Path('/proc/cpuinfo').read_text().splitlines()
                                   if line.startswith('flags'))
        result['meltdown_status'] = Path('/sys/devices/system/cpu/vulnerabilities/meltdown').read_text().strip()
        result['block_delta'] = [a-b for a,b in zip(block_stats(), self.block_before)]
        if self.probes:
            after = self.probe_counts()
            result['mechanism_calls'] = {name: after[name]-self.probe_before[name] for name in self.probes}
            trace = Path('/sys/kernel/debug/tracing')
            for name in self.probes:
                (trace/f'events/p19/{name}/enable').write_text('0')
                descriptor = os.open(trace/'kprobe_events', os.O_WRONLY)
                try:
                    os.write(descriptor, f'-:p19/{name}\n'.encode())
                finally:
                    os.close(descriptor)
        if self.lib:
            path = Path('/run') / f'write-profile-{generation}.json'
            error = self.lib.write_profile_stop(os.fsencode(path))
            if error: raise OSError(-error, 'write profile stop')
        self.channel.send('CMP_WRITE_BOUNDARY', dict(phase='end'))
        host_after = self.channel.receive('write-end.json')
        result['host_delta'] = {process: {key: value-self.host_before[process][key]
                                for key,value in values.items()}
                                for process,values in host_after.items()}
        if self.lib:
            stacks = json.loads(path.read_text())
            counts = Counter(tuple(s['ips']) for s in stacks['stacks'])
            stacks['stacks'] = [dict(count=n, ips=list(ips)) for ips,n in counts.most_common()]
            result['profile'] = stacks
            result['symbols'] = profile_symbols(json.dumps(stacks))
            assert not stacks['lost'] and not stacks['overflow']
        if self.latencies:
            ordered = sorted(self.latencies)
            result['syscalls'] = dict(count=len(ordered), total_ms=sum(ordered)/1e6,
                p50_us=ordered[len(ordered)//2]/1e3, p95_us=ordered[len(ordered)*95//100]/1e3,
                p99_us=ordered[len(ordered)*99//100]/1e3, max_us=ordered[-1]/1e3,
                blocks_ms=[sum(self.latencies[i:i+4096])/1e6 for i in range(0,len(ordered),4096)])
        if self.background:
            self.background.write_text(self.previous_background)
        return result
