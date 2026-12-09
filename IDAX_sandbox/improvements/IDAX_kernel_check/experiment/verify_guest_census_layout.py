#!/usr/bin/env python3
"""Attest the census constants using the existing Guest's exact Kbuild config."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[4]
EXPECTED = {
    'sizeof_page': 64, 'page_mapping': 24, 'address_space_host': 0,
    'inode_i_mode': 0, 'KPF_LRU': 5, 'KPF_ANON': 12,
    'KPF_SWAPBACKED': 14, 'KPF_COMPOUND_TAIL': 16,
}
EXPRESSIONS = ('sizeof(struct page)', 'offsetof(struct page, mapping)',
               'offsetof(struct address_space, host)', 'offsetof(struct inode, i_mode)',
               'KPF_LRU', 'KPF_ANON', 'KPF_SWAPBACKED', 'KPF_COMPOUND_TAIL')


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify(build, helper, output):
    build, helper = build.resolve(), helper.resolve()
    config_hash = sha256(build / '.config')
    image_hash = sha256(build / 'vmlinux')
    config = (build / '.config').read_text()
    required = ('CONFIG_PROC_KCORE', 'CONFIG_PROC_PAGE_MONITOR', 'CONFIG_KALLSYMS', 'CONFIG_DAMON')
    for name in required:
        if name + '=y\n' not in config:
            raise ValueError(name + ' must be enabled')
    symbols = subprocess.check_output(['nm', str(build / 'vmlinux')], text=True)
    symbol = next((line.strip() for line in symbols.splitlines() if line.endswith(' vmemmap_base')), None)
    if not symbol:
        raise ValueError('vmemmap_base missing')
    with tempfile.TemporaryDirectory(prefix='asb-layout-') as temporary:
        probe = Path(temporary)
        (probe / 'Makefile').write_text('obj-m := layout.o\n')
        source = ('#include <linux/mm_types.h>\n#include <linux/fs.h>\n'
                  '#include <uapi/linux/kernel-page-flags.h>\n'
                  'const unsigned long long asb_layout[] '
                  '__attribute__((used, section(".asb_layout"))) = {\n' +
                  ',\n'.join(EXPRESSIONS) + '\n};\n')
        (probe / 'layout.c').write_text(source)
        subprocess.run(['make', '-s', '-C', str(build), 'M=' + str(probe), 'layout.o'], check=True)
        subprocess.run(['objcopy', '--dump-section', '.asb_layout=' + str(probe / 'layout.bin'),
                        str(probe / 'layout.o')], check=True)
        measured = dict(zip(EXPECTED, struct.unpack('<8Q', (probe / 'layout.bin').read_bytes())))
    if measured != EXPECTED:
        raise ValueError('census layout mismatch: ' + repr(measured))
    if sha256(build / '.config') != config_hash or sha256(build / 'vmlinux') != image_hash:
        raise ValueError('kernel artifacts changed during verification')
    result = dict(kernelrelease=(build / 'include/config/kernel.release').read_text().strip(),
                  vmlinux_sha256=image_hash, config_sha256=config_hash,
                  helper_path=str(helper.relative_to(ROOT)), helper_sha256=sha256(helper),
                  measured=measured, required_config={name: 'y' for name in required},
                  vmemmap_base=symbol, checked_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
                  method='External Kbuild layout.o against existing Guest build; objcopy .asb_layout <8Q; nm vmlinux; no kernel rebuild',
                  probe_source_sha256=hashlib.sha256(source.encode()).hexdigest(),
                  invocation='python3 -B ' + str(Path(__file__).resolve().relative_to(ROOT)))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + '\n')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, default=ROOT / 'IDAX_sandbox/build/kernel-asb-guest')
    parser.add_argument('--helper', type=Path, default=ROOT / 'idaxfs/benchmarks/support/agent_cache.py')
    parser.add_argument('--output', type=Path, default=Path(__file__).with_name('guest-census-attestation.json'))
    args = parser.parse_args()
    print(json.dumps(verify(args.build, args.helper, args.output), indent=2))
