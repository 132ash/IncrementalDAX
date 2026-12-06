"""Opt-in perf evidence from the owned guest/host, outside normal measurements.

Software sampling remains usable when nested KVM does not expose a PMU. Failed
hardware events are recorded as unavailable, never silently replaced with zero.
"""
import os
from pathlib import Path
import signal
import subprocess
import shutil
import tempfile
import time


def kvm_counters():
    result = {}
    for path in Path('/sys/kernel/debug/kvm').glob('*'):
        if path.is_file():
            try:
                result[path.name] = int(path.read_text().strip())
            except (OSError, ValueError):
                pass
    return result


class CPUProfile:
    def __init__(self, directory, *, host=False, pids=None, hardware_counters=False):
        self.output = Path(directory)
        self.output.mkdir(parents=True, exist_ok=True)
        # perf mmaps its output: a 9p /out export is unsuitable for recording.
        self.temporary = tempfile.TemporaryDirectory(prefix='idax-perf-', dir='/run')
        self.directory = Path(self.temporary.name)
        candidates = [Path('build/round2-perf'), Path('/host/build/round2-perf')]
        package = next(p.resolve() for p in candidates if (p/'perf').is_file())
        self.perf = str(package/'perf')
        self.env = dict(os.environ, LD_LIBRARY_PATH=str(package/'lib'), DEBUGINFOD_URLS='')
        self.host = host
        self.hardware_counters = hardware_counters
        self.events = {}
        suffix = ':H' if host else ''
        names=('cycles', 'instructions', 'dTLB-load-misses', 'iTLB-load-misses',
               'LLC-load-misses', 'page-faults') if hardware_counters else (('cycles',) if host else ())
        for name in names:
            event = name + (suffix if name != 'page-faults' else '')
            probe = self.run(['stat', '-e', event, '--', 'true'])
            self.events[event] = dict(available=probe.returncode == 0 and
                '<not supported>' not in probe.stderr, probe=probe.stderr)
        selection = ['-p', ','.join(map(str, pids or [os.getpid()]))]
        self.before = kvm_counters() if host else {}
        self.started_ns = time.perf_counter_ns()
        self.streams = []
        self.children = []
        # Software CPU clocks include guest residency in a vCPU thread and
        # attribute it to its host return IP. Hardware host-only cycles avoid
        # that misleading VM-entry hotspot. Guest attachment inherits tools.
        event = 'cycles:H' if host and self.events.get('cycles:H',{}).get('available') else 'cpu-clock'
        self.sample_event = event
        commands = [['record', '--no-buildid', '-e', event, '-F', '199',
                     *(['-g'] if host else []),
                     '-o', str(self.directory/'perf.data'), *selection]]
        available = [k for k, v in self.events.items() if v['available']]
        if available and hardware_counters:
            commands.append(['stat', '-x', ';', '-o', str(self.directory/'stat.txt'),
                             '-e', ','.join(available), *selection])
        for i, command in enumerate(commands):
            stream = (self.directory/f'perf-{i}.log').open('w')
            self.streams.append(stream)
            self.children.append(subprocess.Popen([self.perf, *command], env=self.env,
                stdout=stream, stderr=stream))
        time.sleep(.1)
        if self.children[0].poll() is not None:
            error=(self.directory/'perf-0.log').read_text()
            self.close()
            raise RuntimeError(error)

    def run(self, args):
        return subprocess.run([self.perf, *args], env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def close(self):
        after = kvm_counters() if self.host else {}
        elapsed = time.perf_counter_ns()-self.started_ns
        for child in self.children:
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait()
        for stream in self.streams:
            stream.close()
        kallsyms = self.directory/'kallsyms'
        kallsyms.write_text(Path('/proc/kallsyms').read_text())
        report = self.run(['report', '--stdio', '--no-children', '--percent-limit', '0',
            '--sort', 'symbol,dso', '--fields', 'overhead,period,symbol,dso',
            '--kallsyms', str(kallsyms), '-i', str(self.directory/'perf.data'),
            *(['--symfs','/mnt/native-checkpoint'] if not self.host else [])])
        (self.directory/'report.txt').write_text(report.stdout)
        (self.directory/'report-errors.txt').write_text(report.stderr)
        if self.host:
            stacks = self.run(['script', '--kallsyms', str(kallsyms),
                              '-i', str(self.directory/'perf.data')])
            (self.directory/'stacks.txt').write_text(stacks.stdout)
            (self.directory/'stacks-errors.txt').write_text(stacks.stderr)
        stat = self.directory/'stat.txt'
        result = dict(started_ns=self.started_ns, elapsed_ns=elapsed, events=self.events, sample_event=self.sample_event,
            hardware_counters=self.hardware_counters,
            report=report.stdout,
            report_errors=report.stderr, report_returncode=report.returncode,
            perf_returncodes=[p.returncode for p in self.children],
            stat=stat.read_text() if stat.exists() else '',
            kvm_before=self.before, kvm_after=after,
            kvm_delta={k: v-self.before[k] for k, v in after.items() if k in self.before})
        shutil.copytree(self.directory,self.output,dirs_exist_ok=True)
        self.temporary.cleanup()
        return result
