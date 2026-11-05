#!/usr/bin/env python3
"""Real KVM A14 correctness: lifecycle, shared cache, concurrent POSIX, fsx/fsstress."""
import argparse
import importlib.util
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/filesystem'))
spec = importlib.util.spec_from_file_location('a14_validation', ROOT / 'tests/guest/filesystem/run.py')
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
original_initrd = suite.initrd


def initrd(work, name):
    # Bash reads the init file incrementally across the long-running guest
    # command. Give each VM its own copy so later source edits cannot replay it.
    script = work / 'functional-init.sh'
    shutil.copyfile(ROOT / 'tests/functional/lifecycle_init.sh', script)
    return original_initrd(work, name, str(script.relative_to(ROOT)))


suite.initrd = initrd
original_service = suite.OverlayService
suite.OverlayService = lambda binary, *args, **kw: original_service(ROOT / 'target/release/idax-overlaybd', *args, **kw)
original_fixture = suite.fixture
suite.fixture = lambda work: original_fixture(work, image_mib=128)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', default='basic', choices=('basic', 'kasan', 'kcsan'))
    parser.add_argument('--validation-dir', type=Path, required=True)
    parser.add_argument('--kernel-path', type=Path)
    parser.add_argument('--kernel-append', default='')
    parser.add_argument('--collect-kcsan', action='store_true')
    args = parser.parse_args()
    original_vm = suite.VM
    def configured_vm(*values, **kw):
        if args.kernel_path:
            kw['kernel_path'] = args.kernel_path.resolve()
        kw['kernel_append'] = kw.get('kernel_append', '') + ' ' + args.kernel_append
        kw['extra_args'] = list(kw.get('extra_args', [])) + ['-smp', '16', '-m', '2048']
        vm = original_vm(*values, **kw)
        wait = vm.wait
        vm.wait = lambda marker, timeout=1800: wait(marker, timeout)
        return vm
    suite.VM = configured_vm
    kernel = args.kernel_path or ROOT / f'build/kernel-{args.profile}/arch/x86/boot/bzImage'
    kernel_digest = hashlib.sha256(kernel.read_bytes()).hexdigest()
    for output, source in (
        ('p05-hot-correctness', 'tests/functional/hot_correctness.c'),
        ('p06-shared-correctness', 'tests/functional/shared_correctness.c'),
        ('p07-functional-correctness', 'tests/functional/functional_correctness.c'),
        ('p08-semantics', 'tests/functional/semantics.c'),
        ('p16-fault-around', 'tests/functional/fault_around.c'),
    ):
        subprocess.run(['cc', '-O2', '-g', '-static', '-pthread', '-Wall', '-Wextra',
                        '-o', str(ROOT / 'build' / output), str(ROOT / source)], check=True)
    sys.argv = [sys.argv[0], '--profile', args.profile, '--validation-dir',
                str(args.validation_dir), '--stress']
    if args.collect_kcsan:
        sys.argv.append('--collect-kcsan')
    suite.main()
    log = (args.validation_dir / f'{args.profile}-parent.log').read_text()
    required = ['P05_CORRECTNESS_PASS', 'P06_SHARED_PASS', 'P06_READY_PASS', 'P16_FAULT_AROUND_PASS',
                'A14_READ_RUNS_PASS', 'A11_FSSTRESS', 'P07_FUNCTIONAL', 'P07_TRANSIENT_MMAP_READY', 'P08_SEMANTICS']
    assert all(marker in log for marker in required)
    def extract(marker):
        return next(json.loads(line.split(marker + ' ', 1)[1])
                    for line in log.splitlines() if marker + ' ' in line)
    trace = extract('P05_TRACE')
    assert trace == dict(operations=64, iomap_calls=0, upper_dispatch=0, cached_calls=64)
    shared = extract('P06_TRACE')
    assert shared == dict(operations=64, iomap_calls=0, upper_dispatch=0, source_lookup=0, cached_calls=64)
    functional = extract('P07_FUNCTIONAL')
    assert functional['result'] == 'PASS'
    path = args.validation_dir / f'{args.profile}-summary.json'
    summary = json.loads(path.read_text())
    summary.update(kernel_sha256=kernel_digest, kernel_append=args.kernel_append,
                   private_hotpath_trace=trace, shared_hotpath_trace=shared,
                   shared_cache_checks=True, ready_checks=True, functional=functional,
                   transient_mmap_before_each_checkpoint=32, churn=extract('P07_CHURN'),
                   fault_around_checks=log.count('P16_FAULT_AROUND_PASS'),
                   semantics=extract('P08_SEMANTICS'), image_mib=128, vcpus=16, ram_mib=2048,
                   fsx_seeds=[321, 1024, 2026, 90210, 98765], fsx_operations_per_seed=20000,
                   fsstress_workers=8, fsstress_operations_per_worker=4000)
    path.write_text(json.dumps(summary, indent=2) + '\n')
    print(f'P08_VALIDATION_{summary["result"]} profile={args.profile}', flush=True)


if __name__ == '__main__':
    main()
