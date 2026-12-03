#!/usr/bin/env python3
"""Run production retained-range helpers with allocation and lifetime checks."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def main():
    output = ROOT / 'build/hints-test'
    output.mkdir(parents=True, exist_ok=True)
    types = (ROOT / 'linux/vendor/linux/arch/x86/include/asm/kvm_host.h').read_text()
    types = types[types.index('struct kvm_idax_hint {'):types.index('struct kvm_idax_prefetch {')]
    (output / 'hint_types.h').write_text(types)
    command = ['cc', '-O1', '-g', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-pthread',
               '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-Wl,--build-id=none',
               '-I' + str(output), '-I' + str(ROOT / 'linux/host-kvm'),
               '-I' + str(ROOT / 'linux/vendor/linux/tools/include'),
               str(ROOT / 'tests/host/idax_hints_test.c'),
               str(ROOT / 'linux/vendor/linux/tools/lib/rbtree.c'), '-o', str(output / 'hints-test')]
    with (output / 'result.log').open('w') as log:
        subprocess.run(command, check=True, stdout=log, stderr=subprocess.STDOUT)
        subprocess.run([output / 'hints-test'], check=True, stdout=log, stderr=subprocess.STDOUT)
    print((output / 'result.log').read_text(), end='')


if __name__ == '__main__':
    main()
