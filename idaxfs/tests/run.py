#!/usr/bin/env python3
"""Current storage, guest semantics, sharing and recovery regression suite."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profiles', nargs='+', choices=('basic', 'kasan', 'kcsan'), default=['basic', 'kasan'])
    p.add_argument('--output', type=Path, default=ROOT / 'results' / f'validation-{time.time_ns()}')
    p.add_argument('--build', action='store_true', help='Prepare and rebuild kernels and QEMU')
    p.add_argument('--resume', action='store_true', help='Reuse successful commands in an existing output directory')
    args = p.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=args.resume)
    commands_file = args.output / 'commands.json'
    commands = json.loads(commands_file.read_text()) if args.resume and commands_file.exists() else []
    def run(name, command, settings=None):
        command = list(map(str, command))
        previous = next((c for c in reversed(commands) if c['name'] == name), None)
        if previous:
            assert previous['command'] == command and previous['environment'] == (settings or {}), name
            if previous['exit_code'] == 0:
                print('REUSE', name, flush=True)
                return
            archive = args.output / 'attempts' / f'{name}-{time.time_ns()}'
            archive.mkdir(parents=True)
            log = args.output / f'{name}.log'
            if log.exists():
                log.rename(archive / log.name)
            for option in ('--output', '--validation-dir'):
                if option in command:
                    target = Path(command[command.index(option) + 1]).resolve()
                    assert target.is_relative_to(args.output) and target != args.output
                    if target.exists():
                        target.rename(archive / target.name)
        start = time.monotonic()
        print('START', name, flush=True)
        with (args.output / f'{name}.log').open('x') as log:
            result = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                env=dict(os.environ, **(settings or {})))
        commands.append(dict(name=name, command=command, environment=settings or {},
            exit_code=result.returncode, seconds=time.monotonic() - start))
        (args.output / 'commands.json').write_text(json.dumps(commands, indent=2) + '\n')
        print('FINISH', name, result.returncode, flush=True)
        if result.returncode:
            (args.output / 'summary.json').write_text(json.dumps(dict(result='FAIL',
                profiles=args.profiles, failed_command=name,
                commands=list({c['name']: c for c in commands}.values()),
                attempts=len(commands), attempt_history='commands.json'), indent=2) + '\n')
        result.check_returncode()
    py = sys.executable
    if args.build:
        run('prepare', [py, 'linux/idax/prepare.py'])
        run('qemu', ['bash', 'linux/qemu/build.sh'])
        for profile in args.profiles:
            run('kernel-' + profile, ['bash', 'linux/env/build-kernel.sh', profile])
    run('rust', ['cargo', 'test', '--features', 'overlaybd'])
    run('build-host', ['cargo', 'build', '--release', '--features', 'overlaybd', '--bins'])
    run('python', [py, '-m', 'unittest', 'discover', '-s', 'tests/unit', '-v'])
    host = ROOT / 'target/release'
    base = ROOT / 'tests/functional'
    run('storage', [py, base / 'validate_transaction.py', '--kind', 'storage', '--host', host,
                    '--validation-dir', args.output / 'storage'])
    artifacts = [host / 'idax-control', host / 'idax-overlaybd', ROOT / 'build/qemu/qemu-system-x86_64']
    for profile in args.profiles:
        kernel = ROOT / f'build/kernel-{profile}/arch/x86/boot/bzImage'
        artifacts.append(kernel)
        run('metadata-module-' + profile, ['bash', base / 'metadata_check/build.sh', profile])
        command = [py, base / 'functional_validate.py', '--host', host, '--profile', profile,
            '--kernel-path', kernel, '--metadata-module', ROOT / f'build/p11-metadata-check-{profile}/p11_metadata_check.ko',
            '--validation-dir', args.output / 'functional' / profile]
        if profile == 'kcsan':
            command.append('--collect-kcsan')
        run('functional-' + profile, command)
    if 'basic' in args.profiles:
        source = Path(json.loads((args.output / 'functional/basic/basic-summary.json').read_text())['work'])
        for kind in ('sharing', 'recovery'):
            run(kind, [py, base / 'validate_transaction.py', '--kind', kind, '--host', host,
                '--kernel', ROOT / 'build/kernel-basic/arch/x86/boot/bzImage', source,
                '--validation-dir', args.output / kind])
    if 'kasan' in args.profiles:
        run('writeback-faults', [py, base / 'fault_validate.py', '--host', host,
            '--kernel', ROOT / 'build/kernel-kasan/arch/x86/boot/bzImage', '--output', args.output / 'writeback-faults'])
        common = dict(IDAX_BENCH_DATA_MIB='128', IDAX_BENCH_FILES='2', IDAX_BENCH_THREADS='1',
            IDAX_BENCH_SIZES='65536', IDAX_BENCH_SECONDS='0.05',
            IDAX_BENCH_CPUS=','.join(map(str, range(65, 107, 2))),
            IDAX_BENCH_KERNEL_APPEND='handoff.reclaim_min_pages=64 handoff.reclaim_delay_ms=100')
        for name, mib, pages, extra in (
            ('reclaim', 256, 64, dict(IDAX_BENCH_RECLAIM='1', IDAX_BENCH_TRACK_FAILURE='1',
                                      IDAX_BENCH_TRACK_FAILURE_PAGES='8192', IDAX_BENCH_RESIDENT_MIB='16')),
            ('pinned-page', 512, 4096, dict(IDAX_BENCH_REPLACEMENT_PIN='1', IDAX_BENCH_RESIDENT_MIB='512'))):
            run(name, [py, ROOT / 'benchmarks/support/run.py', '--access', '--systems', 'a14', '--mib', str(mib),
                '--bench-pages', str(pages), '--kernel', ROOT / 'build/kernel-kasan/arch/x86/boot/bzImage',
                '--output', args.output / name], dict(common, **extra))
    if 'kcsan' in args.profiles:
        for kind, extra in (('native-block', []), ('native-dax', ['--dax'])):
            run(kind, [py, base / 'validate_transaction.py', '--kind', 'native', '--host', host,
                '--kernel', ROOT / 'build/kernel-kcsan/arch/x86/boot/bzImage', '--profile', 'kcsan',
                '--output', args.output / kind, *extra])
        run('kcsan-comparison', [py, base / 'compare_kcsan.py', '--results', args.output])
    completed = list({command['name']: command for command in commands}.values())
    summary = dict(result='PASS', profiles=args.profiles, commands=completed,
        attempts=len(commands), attempt_history='commands.json',
        artifacts={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in artifacts})
    (args.output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')


if __name__ == '__main__':
    main()
