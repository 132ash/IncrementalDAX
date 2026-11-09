#!/usr/bin/env python3
"""Current filesystem/AgentENV comparison with pinned CPUs and snapshot verification."""
import hashlib
from array import array
import json
import os
import shutil
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'benchmarks/support'))
import transaction as bench
from page_runs import decode
from baseline_runtime import install, queue_snapshot


def setting(name, default):
    return os.getenv('IDAX_BENCH_' + name, str(default))


SETTINGS = dict(dataset_mib=int(setting('DATA_MIB', 256)), files=int(setting('FILES', 4)),
    vcpus=16, ram_mib=4096, resident_mib=int(setting('RESIDENT_MIB', 1024)),
    read_threads=[int(x) for x in setting('THREADS', '1,16').split(',')],
    read_sizes=[int(x) for x in setting('SIZES', '4096,65536').split(',')],
    read_seconds=float(setting('SECONDS', 5)), read_layouts=['many'],
    p09_suite=setting('SUITE', 'read'), write_modes=setting('WRITE_MODES', '4,5,6,7,8'),
    sync_cycles=int(setting('SYNC_CYCLES', 0)),
    initial_zero_mib=0, window_kib=0, profile=False, single_page_semantics=False,
    compact_handoff=True, cold_read=False,
    direct_verify=setting('DIRECT_VERIFY', 0) == '1',
    metadata_test=setting('METADATA', 0) == '1',
    track_failure_test=setting('TRACK_FAILURE', 0) == '1',
    track_failure_pages=int(setting('TRACK_FAILURE_PAGES', 256)),
    replacement_pin_test=setting('REPLACEMENT_PIN', 0) == '1',
    replacement_test=setting('REPLACEMENT_PIN', 0) == '1',
    reclaim_test=setting('RECLAIM', 0) == '1', reclaim_mode='pressure',
    range_readers=[1, 15], kernel_append=setting('KERNEL_APPEND', ''))
CPUS = [int(x) for x in setting('CPUS', ','.join(map(str, range(2, 44, 2)))).split(',')]
assert len(CPUS) > 16 and len(set(CPUS)) == len(CPUS)
assert set(CPUS) <= os.sched_getaffinity(0)
assert SETTINGS['files'] in (1, 2, 4, 8)
assert SETTINGS['dataset_mib'] % SETTINGS['files'] == 0
assert SETTINGS['dataset_mib'] // SETTINGS['files'] >= 64
original_vm, original_initrd = bench.a9.VM, bench.a9.initrd
original_fixture, original_run_one, original_report = bench.a9.fixture, bench.run_one, bench.report
original_service = bench.OverlayService
selected = Path(setting('BASELINE_BIN', ROOT / 'build/agentenv-durable-target/release/uvm-ublk-daemon'))
baseline_state = install(bench, ROOT, selected, fingerprint=not SETTINGS['direct_verify'])
service = None
host_metrics = None


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


class PinnedVM(original_vm):
    def __init__(self, *args, **kwargs):
        kwargs['extra_args'] = list(kwargs.get('extra_args', ())) + ['-smp', '16', '-m', str(SETTINGS['ram_mib'])]
        kwargs['kernel_append'] = SETTINGS['kernel_append']
        super().__init__(*args, **kwargs)
        try:
            cpus = self.qmp.execute('query-cpus-fast')
            assert len(cpus) == 16
            for cpu in cpus:
                os.sched_setaffinity(cpu['thread-id'], {CPUS[cpu['cpu-index']]})
            bench.a9.save(self.work / 'affinity.json', dict(vcpu_host_cpus=CPUS[:16],
                other_host_cpus=CPUS[16:], qemu_threads=cpus))
        except BaseException:
            self.close()
            raise

    def wait(self, marker, timeout=1800):
        return super().wait(marker, timeout)


class MeasuredService(original_service):
    def __init__(self, *args, **kwargs):
        global service
        super().__init__(*args, **kwargs)
        service = self


def report(vm, marker):
    global host_metrics
    result = original_report(vm, marker)
    if marker == 'CMP_PREPARED' and isinstance(result, bytes):
        if len(result) < 8 or (len(result) - 8) % 16:
            raise ValueError('invalid prepared frame')
        words = array('Q')
        words.frombytes(result)
        if sys.byteorder != 'little':
            words.byteswap()
        result = dict(generation=words[0], changes=words[1::2])
    if marker == 'CMP_PREPARED' and 'change_runs' in result:
        result['changes'] = decode(result.pop('change_runs'), result.pop('change_count'))
    if marker == 'CMP_ACCESS_IO':
        if service is not None:
            host_metrics = service.call('metrics')
        if 'instance' in baseline_state:
            baseline_state['after_access'] = queue_snapshot(baseline_state['instance'].device)
    return result


def fixture(work, **kwargs):
    original = bench.a9.run
    def command(*args, **options):
        if Path(args[0]).name == 'idax-shared-fixture':
            args = (ROOT / 'target/release/idax-shared-fixture', *args[1:])
        if str(args[0]) == 'mkfs.ext4':
            if SETTINGS.get('application_root'):
                fixture = ROOT / SETTINGS['application_root']
                shutil.copytree(fixture / 'testbed', work / 'tree/prettier', symlinks=True)
                shutil.copytree(fixture / 'bin', work / 'tree/app-bin', symlinks=True)
            pages = SETTINGS['dataset_mib'] * 256 // SETTINGS['files']
            for file in range(SETTINGS['files']):
                with (work / 'tree' / f'p08-data-{file}').open('xb') as output:
                    for first in range(0, pages, 256):
                        output.write(b''.join(struct.pack('<Q', (0xA5 << 56) | (file << 48) | (page << 24)) * 512
                            for page in range(first, min(first + 256, pages))))
        return original(*args, **options)
    bench.a9.run = command
    try:
        return original_fixture(work, **kwargs)
    finally:
        bench.a9.run = original


def run_one(parent, manifest, args, system):
    global service, host_metrics
    service = host_metrics = None
    baseline_state.clear()
    for key, value in SETTINGS.items():
        setattr(args, key, value)
    args.method_version = 'async-checkpoint-5' if args.async_checkpoint else 'checkpoint-batching-4'
    args.control_transport = ('virtio-serial-json-ranges-v1' if args.async_checkpoint
                              else 'virtio-serial-json-binary-v1')
    if args.application_root:
        args.application_root = str(Path(args.application_root).resolve().relative_to(ROOT))
    args.cpu_affinity = dict(vcpu_host_cpus=CPUS[:16], other_host_cpus=CPUS[16:], guest_main_cpu=None)
    if not getattr(args, 'direct_verify', False):
        args.artifact_sha256 = {str(path): digest(path) for path in
            (args.kernel, args.control_bin, args.service_bin, selected, ROOT / 'build/qemu/qemu-system-x86_64')}
        args.harness_sha256 = {str(p.relative_to(ROOT)): digest(p) for p in (ROOT/'benchmarks').rglob('*') if p.is_file() and p.suffix in ('.py','.c','.h','.sh','.rs')}
    os.sync()
    discard_verified_images = args.discard_verified_images
    # The dataset oracle below needs the snapshot after transaction-level checks.
    if args.access:
        args.discard_verified_images = False
    try:
        result = original_run_one(parent, manifest, args, system)
    finally:
        args.discard_verified_images = discard_verified_images
    work = Path(result['work'])
    if args.access:
        direct = getattr(args, 'direct_verify', False)
        hashes = [entry for entry in result['access'] if entry['test'] == ('dataset_versions' if direct else 'dataset_sha256')]
        assert len(hashes) == SETTINGS['files']
        with tempfile.TemporaryDirectory(prefix='verify-', dir=work) as temporary:
            for entry in hashes:
                path = Path(temporary) / entry['file']
                subprocess.run(['debugfs', '-R', f'dump /{entry["file"]} {path}', str(work / 'frozen-2.ext4')],
                    check=True, capture_output=True)
                assert path.stat().st_size == entry['bytes']
                if direct:
                    with path.open('rb') as data:
                        for page, version in enumerate(entry['versions']):
                            token = (0xA5 << 56) | (entry['file_number'] << 48) | (page << 24) | version
                            assert data.read(4096) == struct.pack('<Q', token)*512
                    entry.pop('versions')
                else:
                    assert digest(path) == entry['sha256']
        result['dataset_verification'] = dict(result='PASS', bytes=sum(e['bytes'] for e in hashes), files=hashes)
    if host_metrics is not None:
        result['host_metrics_after_access'] = host_metrics
    if system == 'overlaybd':
        result['overlaybd_baseline'] = {k: v for k, v in baseline_state.items() if k != 'instance'}
    result['affinity'] = json.loads((work / 'affinity.json').read_text())
    if args.discard_verified_images:
        for path in work.glob('frozen-*.ext4'):
            path.unlink()
    result['verified_images_retained'] = not args.discard_verified_images
    return result


def main():
    os.sched_setaffinity(0, CPUS[16:])
    sources = [(ROOT / 'benchmarks/workloads/batched_access.c', 'p11-batched-access'),
               (ROOT / 'benchmarks/workloads/timed_write.c', 'p11-timed-write')]
    if SETTINGS['cold_read']:
        sources.append((ROOT / 'benchmarks/workloads/stream_read.c', 'stream-read'))
    for flag, source, binary in (
        ('reclaim_test', 'reclaim.c', 'p09-reclaim'),
        ('reclaim_test', 'read_semantics.c', 'p09-read-semantics'),
        ('track_failure_test', 'track_failure.c', 'p09-track-failure'),
        ('replacement_pin_test', 'reclaim_replacement_pin.c', 'p09-reclaim-replacement-pin'),
        ('metadata_test', 'metadata_growth.c', 'p10-metadata-growth')):
        if SETTINGS[flag]:
            sources.append((ROOT / 'tests/functional' / source, binary))
    if SETTINGS['p09_suite'] == 'range':
        sources.append((ROOT / 'benchmarks/workloads/range_fairness.c', 'p09-range-fairness'))
    for source, binary in sources:
        subprocess.run(['cc', '-O2', '-g', '-Wall', '-Wextra', '-pthread',
            *(['-DP11_PROFILE'] if SETTINGS['profile'] else []), '-I', str(ROOT / 'linux/idax'),
            str(source), '-o', str(ROOT / 'build' / binary)], check=True)
    subprocess.run(['cc', '-O2', '-shared', '-fPIC', '-pthread', '-Wall', '-Wextra', '-Werror',
        str(ROOT / 'benchmarks/workloads/continuous.c'), '-o', str(ROOT / 'build/continuous.so')], check=True)
    subprocess.run(['cc', '-O2', '-shared', '-fPIC', str(ROOT / 'benchmarks/workloads/touch.c'),
        '-o', str(ROOT / 'build/comparison-touch.so')], check=True)
    subprocess.run(['cc', '-O2', '-shared', '-fPIC', '-Wall', '-Wextra', '-Werror',
        '-I', str(ROOT / 'linux/idax'), str(ROOT / 'benchmarks/workloads/handoff.c'),
        '-o', str(ROOT / 'build/checkpoint-handoff.so')], check=True)
    bench.a9.VM = PinnedVM
    bench.a9.initrd = lambda work, suite, guest_init=None: original_initrd(work, suite, 'benchmarks/guest/guest_init.sh')
    bench.a9.fixture = fixture
    bench.OverlayService = MeasuredService
    bench.report, bench.run_one = report, run_one
    for flag, value in {'--mib': '1024', '--rounds': '1'}.items():
        if flag not in sys.argv:
            sys.argv += [flag, value]
    if '--application-root' in sys.argv:
        SETTINGS['application_root'] = str(Path(sys.argv[sys.argv.index('--application-root') + 1]).resolve().relative_to(ROOT))
    bench.main()


if __name__ == '__main__':
    main()
