"""A14 transaction hooks around timed reads and the mmap reclaim oracle."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, '/host/benchmarks/support')
from page_runs import encode

spec = importlib.util.spec_from_file_location('round04_guest', '/host/benchmarks/guest/guest_transaction.py')
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)
params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
config = json.loads((Path('/host') / params['idax.run'] / 'config.json').read_text())
original_emit = bench.emit
original_run, original_attach, original_ioctl = subprocess.run, bench.a10.attach, bench.ioctl
attached = {}


def queue_snapshot(stage):
    root = Path('/sys/class/block/vdb/queue')
    names = ('write_cache', 'fua', 'logical_block_size', 'physical_block_size',
             'max_sectors_kb', 'max_hw_sectors_kb')
    return dict(test='guest_block_queue', stage=stage, device='/dev/vdb',
                **{name: (root/name).read_text().strip() if (root/name).exists() else None for name in names})


def emit(marker, value):
    if marker == 'PREPARED' and isinstance(value, dict) and 'changes' in value:
        value = dict(value)
        changes = value.pop('changes')
        value.update(change_runs=encode(changes), change_count=len(changes))
    return original_emit(marker, value)


def attach(control, view, *args, **kwargs):
    attached.update(control=control, view=view)
    return original_attach(control, view, *args, **kwargs)


def ioctl(control, command, value, *args, **kwargs):
    if command == 14 and 'resident_mib' in config:
        value.capacity = min(config['resident_mib'], config['mib']) * 256
    return original_ioctl(control, command, value, *args, **kwargs)


def run(args, *a, **kw):
    if not isinstance(args, list) or args[0] != '/host/build/comparison-access':
        return original_run(args, *a, **kw)
    root = str(Path(args[1]).parent)
    command = ['/host/build/p11-batched-access', root,
               str(config['dataset_mib']), str(config['files']),
               ','.join(map(str, config['read_threads'])),
               ','.join(map(str, config['read_sizes'])), str(config['read_seconds']),
               ','.join(config['read_layouts']), str(attached.get('view', -1))]
    command += [str(config.get('initial_zero_mib', 0)), str(config['window_kib'])]
    if config.get('p09_suite') == 'write':
        command = ['/host/build/p11-timed-write', root, str(config['dataset_mib']),
                   str(config['files']), ','.join(map(str, config['read_threads'])),
                   str(config['read_seconds']), str(attached.get('view', -1)), config['write_modes'],
                   str(config['window_kib']), str(config.get('sync_cycles', 0))]
    elif config.get('p09_suite') == 'range':
        command = ['/host/build/p09-range-fairness', root, str(config['dataset_mib']),
                   str(config['files']), ','.join(map(str, config['range_readers'])),
                   str(config['read_seconds']), str(attached.get('view', -1))]
    before = bench.a10.status(**attached) if attached else None
    queue_before = queue_snapshot('before_probe')
    diagnostics = config.get('profile') or config.get('single_page_semantics')
    if diagnostics:
        sys.path.insert(0, '/host/benchmarks/support')
        from diagnostics import memory_snapshot, profile_symbols
        metadata_before = memory_snapshot(attached, 'before_probe')
    try:
        def measured(command):
            rows = []
            child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                env=dict(os.environ, IDAX_BENCH_BOUNDARIES='1'))
            try:
                for line in child.stdout:
                    if line.startswith('{'):
                        value = json.loads(line)
                        if value.get('test') == 'host_boundary':
                            emit('IO_BOUNDARY', value)
                            observation = bench.channel.receive('io-boundary.json')
                            rows.append(json.dumps({**observation, 'test': 'host_observation'}) + '\n')
                            child.stdin.write('1\n')
                            child.stdin.flush()
                            continue
                    rows.append(line)
                code = child.wait()
                if code:
                    raise subprocess.CalledProcessError(code, command, ''.join(rows))
                return subprocess.CompletedProcess(command, code, ''.join(rows), '')
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        cold = ''
        if config.get('cold_read'):
            emit('IO_BOUNDARY', dict(phase='cold-reset', workload='stream_read'))
            state = bench.channel.receive('io-boundary.json')
            cold = json.dumps(dict(test='cold_host_cache', **state)) + '\n'
            cold += measured(['/host/build/stream-read', args[1]]).stdout
        if config.get('cold_only'):
            assert config.get('cold_read')
            Path('/run/p08-expected.bin').write_bytes(b'\0' * (config['dataset_mib'] * 256 * 4))
            result = subprocess.CompletedProcess(command, 0, '', '')
        else:
            result = measured(command)
        result.stdout += cold
        result.stdout += json.dumps(queue_before) + '\n'
        result.stdout += json.dumps(queue_snapshot('after_probe')) + '\n'
        if diagnostics:
            result.stdout += json.dumps(metadata_before) + '\n'
            result.stdout += json.dumps(memory_snapshot(attached, 'after_probe')) + '\n'
        if config.get('profile'):
            result.stdout += json.dumps(profile_symbols(result.stdout)) + '\n'
        if config.get('single_page_semantics'):
            extra = original_run(['/host/build/p11-single-page-semantics', root],
                                 check=True, capture_output=True, text=True, timeout=180)
            result.stdout += extra.stdout
            result.stdout += json.dumps(memory_snapshot(attached, 'after_semantics')) + '\n'
        if config.get('metadata_test'):
            assert attached
            extra = original_run(['/host/build/p10-metadata-growth', root, str(attached['view'])],
                                 check=True, capture_output=True, text=True, timeout=300)
            result.stdout += extra.stdout
        if config.get('track_failure_test'):
            assert attached
            extra = original_run(['/host/build/p09-track-failure', root, str(attached['view']),
                                  str(config.get('track_failure_pages', 256))],
                                 check=True, capture_output=True, text=True, timeout=120)
            result.stdout += extra.stdout
        if config.get('replacement_test'):
            assert attached, 'replacement reclaim requires A14'
            probe = 'p09-reclaim-replacement-pin' if config.get('replacement_pin_test') else 'p09-reclaim-replacement'
            extra = original_run(['/host/build/' + probe, root, str(attached['view'])],
                                 check=True, capture_output=True, text=True, timeout=120)
            result.stdout += extra.stdout
        if config['reclaim_test']:
            assert attached, 'mmap reclaim requires A14'
            if config['reclaim_mode'] == 'pressure':
                semantics = original_run(['/host/build/p09-read-semantics', root],
                                         check=True, capture_output=True, text=True, timeout=120)
                result.stdout += semantics.stdout
            extra = original_run(['/host/build/p09-reclaim', root, str(attached['view']),
                                  str(config['dataset_mib'] // config['files']), config['reclaim_mode']],
                                 check=True, capture_output=True, text=True, timeout=240)
            result.stdout += extra.stdout
    except subprocess.CalledProcessError as error:
        print(error.stdout or '', flush=True)
        print(error.stderr or '', flush=True)
        raise
    if attached:
        result.stdout += json.dumps(dict(test='resident_status', before=before, after=bench.a10.status(**attached))) + '\n'
    oracle = Path('/run/p08-expected.bin').read_bytes()
    pages = config['dataset_mib'] * 256 // config['files']
    assert len(oracle) == pages * config['files'] * 4
    for file in range(config['files']):
        if config.get('direct_verify'):
            versions = [struct.unpack_from('<I', oracle, (file*pages+page)*4)[0] for page in range(pages)]
            result.stdout += json.dumps(dict(test='dataset_versions', file=f'p08-data-{file}',
                file_number=file, bytes=pages*4096, versions=versions)) + '\n'
            continue
        h = hashlib.sha256()
        for page in range(pages):
            version, = struct.unpack_from('<I', oracle, (file * pages + page) * 4)
            token = (0xA5 << 56) | (file << 48) | (page << 24) | version
            h.update(struct.pack('<Q', token) * 512)
        result.stdout += json.dumps(dict(test='dataset_sha256', file=f'p08-data-{file}', bytes=pages*4096, sha256=h.hexdigest())) + '\n'
    def watchdog():
        time.sleep(90)
        Path('/proc/sysrq-trigger').write_text('w\n')
    threading.Thread(target=watchdog, daemon=True).start()
    return result


bench.emit = emit
bench.a10.attach = attach
bench.ioctl = ioctl
subprocess.run = run
bench.main()
