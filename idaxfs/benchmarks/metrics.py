"""Per-process observations; RSS includes VM infrastructure, not unique data pages."""
import os
import resource
import subprocess
from pathlib import Path
import threading
import time


def daemon_pid(launcher, name):
    """Find the executable below sudo; launcher CPU/RSS is not daemon usage."""
    pending = [launcher]
    while pending:
        pid = pending.pop()
        base = Path(f'/proc/{pid}')
        argv0 = (base / 'cmdline').read_bytes().split(b'\0', 1)[0].decode()
        if Path(argv0).name == name:
            return pid
        pending.extend(int(p) for p in (base / f'task/{pid}/children').read_text().split())
    raise RuntimeError(f'{name} not found below launcher {launcher}')


class ProcessMonitor:
    def __init__(self, pids, retain_last=False):
        self.pids = pids
        self.retain_last = retain_last
        self.last = {}
        self.started = time.monotonic()
        self.stop = threading.Event()
        self.peak = {}
        self.start = self.read(boundary=True)
        self.thread = threading.Thread(target=self.sample, daemon=True)
        self.thread.start()

    def read(self, *, boundary=False):
        values = {}
        for role, pid in self.pids.items():
            base = Path(f'/proc/{pid}')
            try:
                stat = (base / 'stat').read_text().rsplit(')', 1)[1].split()
                status = dict(line.split(':', 1) for line in (base / 'status').read_text().splitlines())
                data = dict(cpu_ms=(int(stat[11]) + int(stat[12])) * 1000 / os.sysconf('SC_CLK_TCK'),
                    threads=int(status['Threads']),
                    rss_bytes=int(status.get('VmRSS', '0 kB').split()[0]) * 1024,
                    swap_bytes=int(status.get('VmSwap', '0 kB').split()[0]) * 1024)
                try:
                    data.update({k: int(v) for k, v in (line.split(':') for line in (base / 'io').read_text().splitlines())})
                except PermissionError:
                    if boundary and os.environ.get('IDAX_METRICS_IO') == '1':
                        observed = subprocess.check_output(['sudo', '-n', 'cat', str(base/'io')], text=True)
                        data.update({k: int(v) for k, v in (line.split(':') for line in observed.splitlines())})
                    else:
                        data['io_unavailable'] = 'proc permission (root-owned stock daemon)'
                if role == 'controller':
                    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
                    data['completed_child_cpu_ms'] = (usage.ru_utime + usage.ru_stime) * 1000
                values[role] = data
            except FileNotFoundError:
                values[role] = {'unavailable': 'process exited'}
        return values

    def sample(self):
        while not self.stop.wait(.05):
            for role, data in self.read().items():
                if self.retain_last and 'cpu_ms' in data:
                    self.last[role] = dict(data, observed_seconds=time.monotonic()-self.started)
                peak = self.peak.setdefault(role, {})
                for key in ('rss_bytes', 'swap_bytes', 'threads'):
                    peak[key] = max(peak.get(key, 0), data.get(key, 0))

    @staticmethod
    def delta(before, after):
        return {role: {k: v - before[role][k] for k, v in data.items()
                if k in before[role] and isinstance(v, (int, float)) and k not in ('rss_bytes', 'swap_bytes', 'threads')}
                for role, data in after.items()}

    def finish(self):
        self.stop.set()
        self.thread.join(timeout=5)
        end = self.read(boundary=True)
        if self.retain_last:
            for role, data in end.items():
                if 'unavailable' in data and role in self.last:
                    end[role] = dict(self.last[role], final_observation='last-live-sample')
        return dict(pids=self.pids, metrics_version=2, elapsed_seconds=time.monotonic() - self.started, start=self.start, end=end, delta=self.delta(self.start, end),
            sampled_peak=self.peak, sample_interval_ms=50)
