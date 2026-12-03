"""Host function timing and worker CPU for separate K2 diagnostic runs."""
import os
from pathlib import Path
import re
import time


class HostProbe:
    def __init__(self, sessions, output, label, fault_waits=False, filter_threads=False, extra_roots=()):
        from sparse_agent import processes
        self.pids = [row['pid'] for row in processes(sessions)]
        self.output = Path(output)/(label+'-host-trace.txt')
        self.fault_waits = fault_waits
        self.coordinates = None
        if fault_waits:
            self.coordinates = [dict(pci=s.guest.vm.qmp.execute('query-pci'),
                                      bindings=s.guest.vm.qmp.execute('x-query-idax'))
                                for s in sessions]
        self.path = Path('/sys/kernel/debug/tracing/instances')/(
            'idax-host-'+str(os.getpid())+'-'+str(time.monotonic_ns()))
        available = {line.split()[0] for line in
                     Path('/sys/kernel/debug/tracing/available_filter_functions').read_text().splitlines()}
        roots = ('kvm_mmu_page_fault', 'kvm_arch_vcpu_pre_fault_memory',
                 'kvm_arch_vm_ioctl', 'do_madvise', 'memremap_pages',
                 'memunmap_pages', 'filemap_fault', 'handle_mm_fault',
                 'get_user_pages_remote', 'pin_user_pages_remote', 'vfs_fadvise') + tuple(extra_roots)
        self.functions = sorted(name for name in available if any(
            name == root or name.startswith(root+'.') for root in roots))
        self.path.mkdir()
        try:
            for name, value in (('tracing_on', '0'), ('buffer_size_kb', '4096'),
                                ('set_ftrace_filter', '\n'.join(self.functions)),
                                ('current_tracer', 'function_graph'),
                                ('options/funcgraph-tail', '1'),
                                ('options/sleep-time', '1' if fault_waits else '0')):
                (self.path/name).write_text(value)
            if fault_waits:
                (self.path/'options/funcgraph-abstime').write_text('1')
                (self.path/'options/funcgraph-proc').write_text('1')
                (self.path/'events/kvm/kvm_page_fault/enable').write_text('1')
            self.before = self.threads()
            self.traced_tids = sorted(self.before) if filter_threads else []
            if self.traced_tids:
                (self.path/'set_ftrace_pid').write_text('\n'.join(self.traced_tids))
                if fault_waits:
                    (self.path/'events/kvm/kvm_page_fault/filter').write_text(
                        ' || '.join('common_pid == '+tid for tid in self.traced_tids))
            (self.path/'tracing_on').write_text('1')
        except BaseException:
            self.close()
            raise

    def threads(self):
        result = {}
        for pid in self.pids:
            for path in Path('/proc').joinpath(str(pid), 'task').glob('*/stat'):
                try:
                    text = path.read_text()
                except FileNotFoundError:
                    continue
                fields = text[text.rindex(')')+2:].split()
                result[str(path.parent.name)] = dict(pid=pid,
                    name=text[text.index('(')+1:text.rindex(')')],
                    user_ticks=int(fields[11]), system_ticks=int(fields[12]))
        return result

    def close(self):
        if not self.path.exists():
            return None
        (self.path/'tracing_on').write_text('0')
        after = self.threads()
        content = (self.path/'trace').read_text()
        self.output.write_text(content)
        overrun = sum(int(n) for path in (self.path/'per_cpu').glob('cpu*/stats')
                      for n in re.findall(r'^overrun:\s*(\d+)', path.read_text(), re.M))
        self.path.rmdir()
        before = getattr(self, 'before', {})
        rows = []
        for tid, row in after.items():
            old = before.get(tid, {})
            rows.append(dict(tid=tid, pid=row['pid'], name=row['name'],
                **{key: row[key]-old.get(key, 0) for key in ('user_ticks', 'system_ticks')}))
        return dict(trace=self.output.name, functions=self.functions,
                    overrun=overrun, hz=os.sysconf('SC_CLK_TCK'), threads=rows,
                    traced_tids=getattr(self,'traced_tids',[]),
                    sleep_time=self.fault_waits, coordinates=self.coordinates)
