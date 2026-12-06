"""Opt-in, owned-host trace of demand faults, EPT population and invalidation.

Kprobes are installed only for this independent diagnostic run. Raw records stay
in results; none of this runs in a normal benchmark or in the storage hot path.
"""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time


class WindowProfile:
    def write_probe(self, command):
        # tracefs rejects the seek performed by Python's append-mode file.
        fd = os.open(self.probes, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, (command+'\n').encode())
        finally:
            os.close(fd)

    def __init__(self, output):
        self.output = Path(output)
        self.output.mkdir()
        self.temporary = tempfile.TemporaryDirectory(prefix='idax-window-', dir='/run')
        self.directory = Path(self.temporary.name)
        package = Path('build/round2-perf').resolve()
        self.perf = str(package/'perf')
        self.env = dict(os.environ, LD_LIBRARY_PATH=str(package/'lib'), DEBUGINFOD_URLS='')
        self.probes = Path('/sys/kernel/debug/tracing/kprobe_events')
        specs = [
            ('pf', 'p', 'kvm_mmu_page_fault', 'gpa=%si:x64'),
            ('pf_done', 'r', 'kvm_mmu_page_fault', 'result=$retval:s64'),
            ('prepare', 'p', 'kvm_arch_vcpu_pre_fault_memory', 'gpa=+0(%si):x64 bytes=+8(%si):u64'),
            ('prepare_done', 'r', 'kvm_arch_vcpu_pre_fault_memory', 'bytes=$retval:s64'),
            ('zap', 'p', 'kvm_mmu_notifier_invalidate_range_start', ''),
            ('zap_done', 'r', 'kvm_mmu_notifier_invalidate_range_start', ''),
            ('tlb', 'p', 'kvm_flush_remote_tlbs', ''),
            ('tlb_done', 'r', 'kvm_flush_remote_tlbs', ''),
            ('tlb_range', 'p', 'kvm_flush_remote_tlbs_range', ''),
            ('tlb_range_done', 'r', 'kvm_flush_remote_tlbs_range', ''),
        ]
        self.names = []
        self.child = None
        try:
            for name, kind, symbol, fields in specs:
                self.write_probe(f'{kind}:idax_r3/{name} {symbol} {fields}')
                self.names.append(name)
            self.stream = (self.directory/'record.log').open('w')
            self.started_ns = time.monotonic_ns()
            command = [self.perf, 'record', '--no-buildid', '--clockid', 'mono', '-a', '-m', '2048',
                       '-o', str(self.directory/'trace.data'), '-e', 'idax_r3:*',
                       '-e', 'kvmmmu:kvm_mmu_spte_requested',
                       '-e', 'kvmmmu:kvm_tdp_mmu_spte_changed', '--filter', 'level <= 2',
                       '-e', 'kvm:kvm_exit', '--filter', 'exit_reason == 48 || exit_reason == 49']
            self.child = subprocess.Popen(command, env=self.env, stdout=self.stream, stderr=self.stream)
            time.sleep(.1)
            if self.child.poll() is not None:
                raise RuntimeError((self.directory/'record.log').read_text())
        except BaseException:
            self.close()
            raise

    def close(self):
        stopped = time.monotonic_ns()
        if self.child is not None:
            self.child.send_signal(signal.SIGINT)
            self.child.wait(timeout=30)
            self.stream.close()
        profile = Path('/sys/kernel/debug/tracing/kprobe_profile').read_text()
        (self.directory/'kprobe-profile.txt').write_text(profile)
        for name in reversed(self.names):
            self.write_probe(f'-:idax_r3/{name}')
        self.names.clear()
        if self.child is not None:
            with (self.directory/'events.txt').open('w') as out, (self.directory/'script.log').open('w') as err:
                result = subprocess.run([self.perf, 'script', '--ns', '--show-lost-events',
                    '-F', 'comm,pid,tid,time,event,trace', '-i', str(self.directory/'trace.data')],
                    env=self.env, stdout=out, stderr=err)
            metadata = dict(started_ns=self.started_ns, stopped_ns=stopped,
                actual_spte=True, mmio_exit_49=True, clock='CLOCK_MONOTONIC',
                record_returncode=self.child.returncode, script_returncode=result.returncode,
                probes=profile)
        else:
            metadata = dict(error='trace did not start')
        shutil.copytree(self.directory, self.output, dirs_exist_ok=True)
        self.temporary.cleanup()
        return metadata
