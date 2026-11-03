#!/usr/bin/env python3
"""Compare KCSAN access sites and stacks with the matching native kernel."""
import argparse
from collections import Counter, defaultdict
import json
import hashlib
from pathlib import Path
import re
import subprocess

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
DEFAULT = ROOT / 'results/current/validation'
ACCESS = re.compile(r'(?:race at unknown origin, with )?(read-write|read|write)( \(marked\))? to \S+ of (\d+) bytes')
FRAME = re.compile(r'\s*([\w.$]+)(\+0x[0-9a-f]+/0x[0-9a-f]+)')


def relative(path):
    path = path.resolve()
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def access_evidence(results, expected_kernel):
    output = results / 'kcsan-access-sites.txt'
    if output.exists():
        return relative(output)
    build = ROOT / 'build/kernel-kcsan'
    image, vmlinux = build / 'arch/x86/boot/bzImage', build / 'vmlinux'
    if not image.exists() or not vmlinux.exists():
        return None
    if hashlib.sha256(image.read_bytes()).hexdigest() != expected_kernel:
        return None
    cases = {'ext4_mb_good_group': (0xa4, 0xba), 'mb_free_blocks': (0x2e1, 0x462),
             'mb_mark_used': (0x4c1,), 'jbd2_journal_commit_transaction': (0x23b, 0x2d9d),
             'ext4_journal_check_start': (0xec,)}
    sections = [f'kernel_sha256={expected_kernel}',
                'vmlinux_sha256=' + hashlib.sha256(vmlinux.read_bytes()).hexdigest()]
    try:
        for function, offsets in cases.items():
            assembly = subprocess.check_output(
                ['objdump', '-d', '--disassemble=' + function, str(vmlinux)], text=True)
            symbol = re.search(r'^([0-9a-f]+) <' + function + '>:', assembly, re.M)
            if symbol is None:
                return None
            base = int(symbol[1], 16)
            lines = assembly.splitlines()
            for offset in offsets:
                instruction = re.compile(r'\s*' + format(base + offset, 'x') + ':')
                index = next((i for i, line in enumerate(lines) if instruction.match(line)), None)
                if index is None:
                    return None
                sections.append(f'{function}+0x{offset:x}\n' + '\n'.join(lines[max(0, index - 10):index + 6]))
    except (OSError, subprocess.CalledProcessError):
        return None
    output.write_text('\n\n'.join(sections) + '\n')
    return relative(output)


def reports(path):
    found, current, access = [], None, None
    for line_number, text in enumerate(path.read_text().splitlines(), 1):
        text = re.sub(r'^\[\s*[\d.]+\]\s?', '', text)
        if 'BUG: KCSAN: data-race in ' in text:
            current = dict(signature=text.split('data-race in ', 1)[1], log=relative(path),
                           line=line_number, accesses=[])
            found.append(current)
            access = None
        elif current:
            match = ACCESS.match(text)
            if match:
                access = dict(description=text, operation=match[1], marked=bool(match[2]),
                              bytes=int(match[3]), frames=[], sites=[])
                current['accesses'].append(access)
            elif access and (match := FRAME.fullmatch(text)):
                access['frames'].append(match[1])
                access['sites'].append(match[1] + match[2])
            elif text.startswith('value changed:'):
                current['value_changed'] = text.removeprefix('value changed:').strip()
            if text.startswith('====='):
                current = access = None
    for report in found:
        # Early-boot reports can lack stacks. Keep them visible and unresolved,
        # rather than crashing the parser or matching two empty site keys.
        report['complete_access_sites'] = bool(report['accesses']) and all(
            a['sites'] for a in report['accesses'])
        report['idax_dispatch_frames'] = sorted({frame for access in report['accesses']
            for frame in access['frames'] if frame.startswith('idax_')})
        for access in report['accesses']:
            access['primary_frames'] = access['frames'][:4]
    return found


def site_key(report):
    return sorted((a['operation'], a['marked'], a['bytes'], a['sites'][0])
                  for a in report['accesses'] if a['sites'])


def collect(path, category, expected_kernel=None):
    summary_path = path.parent / 'summary.json'
    summary = json.loads(summary_path.read_text())
    if expected_kernel:
        assert summary['kernel_sha256'] == expected_kernel, f'kernel mismatch: {summary_path}'
    assert summary['result'].startswith('FUNCTIONAL_PASS'), str(summary_path)
    rows = reports(path)
    for report in rows:
        report.update(category=category, kernel_sha256=summary['kernel_sha256'])
    return rows


def same_field(primary, native):
    # The native DAX run sees setting FULL_COMMIT_ONGOING; the observed writer
    # may clear it. Both are stores to journal_t.j_flags, read at the same site.
    if primary['signature'] != 'ext4_journal_check_start / jbd2_journal_commit_transaction':
        return False
    valid = {('read', 'ext4_journal_check_start+0xec/0x160'),
             ('write', 'jbd2_journal_commit_transaction+0x23b/0x3280'),
             ('write', 'jbd2_journal_commit_transaction+0x2d9d/0x3280')}
    return all(len(r['accesses']) == 2 and all(a['bytes'] == 8 and a['sites']
        and (a['operation'], a['sites'][0]) in valid for a in r['accesses']) for r in (primary, native))


NOTES = {
    'wq_worker_tick / wq_worker_tick': 'Observed before device creation at boot. The report has no access stacks; retain it as unresolved. Shared pwq CPU-time statistics are a candidate, not a proved access match.',
    'ext4_fill_raw_inode / ext4_truncate': 'Final kernel disassembly: truncate+0x54f atomically sets EXT4_STATE_DA_ALLOC_CLOSE, bit 35 of ext4_inode_info.i_flags; fill_raw_inode+0x45c reads that 64-bit word and serializes only the low 32 bits. Native exact-pair evidence is still absent.',
    'process_one_work+0x16a/0x770': 'Baseline disassembly reads worker->task->se.sum_exec_runtime at task offset 0xe8; scheduler runtime accounting can update this during an interrupt. This is not an access to the IDAX work payload. Native reproduction is still required by strict classification.',
    '_find_next_zero_bit / ext4_free_inode': 'ext4 find_inode_bit scans the inode bitmap before taking the group lock; ext4_free_inode clears a bit under that lock. Allocation tests/claims the candidate under the group lock and repeats the scan on collision. IDAX reclaim_cache triggers iput; the competing bitmap accesses are in ext4.',
    '_find_next_bit+0x3b/0xc0': 'Scheduler nohz idle balancing read site.',
    'vring_interrupt+0xd3/0x100': 'Virtio interrupt used-ring index read.',
    'virtqueue_get_buf_ctx+0x253/0x530': 'Virtio block completion used-ring index read.',
    '__percpu_counter_sum+0x97/0xf0': 'Native ext4 free-cluster accounting reads a per-CPU counter.',
    'ext4_mb_good_group / mb_mark_used': 'Both native access sites address ext4_group_info.bb_fragments (offset 0x18); allocation callers may differ.',
    'ext4_mb_good_group / mb_free_blocks': 'The observed sites address ext4_group_info.bb_free (offset 0x14). Same-signature reports at +0x462/+0xba instead address bb_fragments (0x18) and are recorded as field variants.',
    'ext4_journal_check_start / jbd2_journal_commit_transaction': 'The reader tests JBD2_ABORT in journal_t.j_flags. Writer +0x23b sets bit 0x200; +0x2d9d clears bits 0x300 in that same word. The current native DAX run reproduces the same field with the set site.',
    'xas_clear_mark / xas_find_marked': 'The competing accesses are native folio writeback completion and filemap tag lookup. Exact stacks and offsets are compared below.',
}


def source_evidence():
    locations = {
        'linux/vendor/linux/fs/ext4/ext4.h': ('ext4_grpblk_t\tbb_free;', 'ext4_grpblk_t\tbb_fragments;'),
        'linux/vendor/linux/fs/ext4/mballoc.c': ('e4b->bd_info->bb_free += count;', 'free = grp->bb_free;',
            'We need to check again after locking the block group.'),
        'linux/vendor/linux/fs/ext4/ext4_jbd2.c': ('if (journal && is_journal_aborted(journal))',),
        'linux/vendor/linux/fs/jbd2/commit.c': ('journal->j_flags |= JBD2_FULL_COMMIT_ONGOING;',
            'journal->j_flags &= ~JBD2_FULL_COMMIT_ONGOING;'),
    }
    result = []
    for path, needles in locations.items():
        data = (ROOT / path).read_bytes()
        lines = data.decode().splitlines()
        result.append(dict(path=path, sha256=hashlib.sha256(data).hexdigest(),
            sites=[dict(line=i + 1, text=line.strip()) for needle in needles
                   for i, line in enumerate(lines) if needle in line]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=DEFAULT)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    output = args.output or args.results / 'kcsan-comparison.json'
    summary = json.loads((args.results / 'functional/kcsan/kcsan-summary.json').read_text())
    kernel = summary['kernel_sha256']
    primary = reports(args.results / 'functional/kcsan/kcsan-parent.log')
    native = []
    sources = [(p, 'native_current') for p in sorted(args.results.glob('native*/guest.log'))]
    for path, category in sources:
        if (path.parent / 'summary.json').exists():
            native.extend(collect(path, category, kernel if category == 'native_current' else None))
    grouped = defaultdict(list)
    unresolved = []
    for observation in primary:
        candidates = [r for r in native if r['signature'] == observation['signature']]
        exact = [r for r in candidates if observation['complete_access_sites'] and
                 r['complete_access_sites'] and site_key(r) == site_key(observation)]
        current = [r for r in exact if r['category'] == 'native_current']
        field = [r for r in candidates if observation['complete_access_sites'] and
                 r['complete_access_sites'] and r['category'] == 'native_current' and same_field(observation, r)]
        if current:
            classification, evidence = 'native_current_same_access_sites', current
        elif field:
            classification, evidence = 'native_current_same_field', field
        elif exact:
            classification, evidence = 'native_historical_same_access_sites', exact
        elif observation['signature'] == 'ext4_mb_good_group / mb_free_blocks' and candidates and site_key(observation) == [
            ('read', False, 4, 'ext4_mb_good_group+0xa4/0x1c0'),
            ('write', False, 4, 'mb_free_blocks+0x2e1/0xc00')]:
            classification, evidence = 'native_allocator_field_variant', candidates
        else:
            classification, evidence = 'unresolved', candidates
            unresolved.append(dict(log=observation['log'], line=observation['line'], signature=observation['signature']))
        observation['classification'] = classification
        # Keep the complete competing stacks, not just a signature-name hit.
        observation['evidence'] = evidence[:2]
        observation['same_primary_stack_evidence'] = [r for r in candidates if all(
            any(a['operation'] == b['operation'] and a['bytes'] == b['bytes'] and a['sites'][:3] == b['sites'][:3]
                for b in r['accesses']) for a in observation['accesses'])][:2]
        grouped[observation['signature']].append(observation)
    comparisons = [dict(signature=signature, count=len(rows),
                       classifications=dict(Counter(r['classification'] for r in rows)),
                       analysis=NOTES.get(signature), observations=rows)
                   for signature, rows in grouped.items()]
    result = dict(reports=len(primary), signatures=len(grouped), kernel_sha256=kernel,
                  classification_counts=dict(Counter(r['classification'] for r in primary)),
                  method='Match access operation, width and first-frame offset; preserve primary/full stacks. Current native controls require the exact kernel hash. Same-field and field-variant cases are explicit.',
                  native_sources=[dict(log=relative(path), category=category) for path, category in sources],
                  static_access_evidence=access_evidence(args.results, kernel),
                  static_source_evidence=source_evidence(),
                  comparisons=comparisons, unresolved=unresolved)
    output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: result[k] for k in ('reports', 'signatures', 'classification_counts', 'unresolved')}, indent=2))
    if unresolved:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
