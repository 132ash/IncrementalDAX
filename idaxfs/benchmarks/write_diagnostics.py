"""Opt-in write-only measurements; all collection finishes before checkpoint."""
from collections import Counter
import ctypes as C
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


def host_boundary(vm, channel, value, backend_pid):
    def counters(pid):
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        ticks = os.sysconf('SC_CLK_TCK')
        return dict(minor_faults=int(fields[7]), major_faults=int(fields[9]),
                    user_ms=int(fields[11])*1000/ticks, system_ms=int(fields[12])*1000/ticks)
    names = ('exits', 'pf_taken', 'pf_fixed', 'pf_guest', 'mmio_exits',
             'insn_emulation', 'remote_tlb_flush')
    values = subprocess.check_output(['sudo', '-n', 'cat',
        *(f'/sys/kernel/debug/kvm/{name}' for name in names)], text=True).split()
    channel.send('write-' + value['phase'] + '.json',
                 dict(qemu=counters(vm.process.pid), backend=counters(backend_pid),
                      kvm=dict(zip(names, map(int, values)))))


def block_stats():
    return [int(v) for v in Path('/sys/block/vdb/stat').read_text().split()]


class WriteDiagnostic:
    def __init__(self, work, options, fd, mapping, size, dax, channel):
        self.work, self.options = work, options
        self.fd, self.mapping, self.size = fd, mapping, size
        self.dax = dax
        self.channel = channel
        self.latencies = []
        self.original = os.pwrite
        self.lib = None
        self.background = None

    def prepare(self):
        mode = self.options['variant']
        self.pool_prefault = None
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
        if mode in ('unmapped', 'pool-prefault-unmapped'):
            self.mapping.close()
        elif mode == 'empty-ptes':
            libc = C.CDLL(None, use_errno=True)
            libc.madvise.argtypes = (C.c_void_p, C.c_size_t, C.c_int)
            assert libc.madvise(self.mapping.address, self.size, 4) == 0
        self.channel.send('CMP_WRITE_BOUNDARY', dict(phase='begin'))
        self.host_before = self.channel.receive('write-begin.json')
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
        self.block_before = block_stats()
        self.usage_before = resource.getrusage(resource.RUSAGE_SELF)
        self.cpu_before = time.thread_time_ns()

    def finish(self, generation, elapsed_ms):
        cpu = time.thread_time_ns() - self.cpu_before
        usage = resource.getrusage(resource.RUSAGE_SELF)
        os.pwrite = self.original
        result = dict(options=self.options, elapsed_ms=elapsed_ms, thread_cpu_ms=cpu/1e6,
                      prewrite_ms=getattr(self, 'prewrite_ms', 0), pool_prefault=self.pool_prefault)
        result['usage'] = {key: getattr(usage, key) - getattr(self.usage_before, key)
                           for key in ('ru_utime', 'ru_stime', 'ru_minflt', 'ru_majflt',
                                       'ru_nvcsw', 'ru_nivcsw', 'ru_inblock', 'ru_oublock')}
        result['block_delta'] = [a-b for a,b in zip(block_stats(), self.block_before)]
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
