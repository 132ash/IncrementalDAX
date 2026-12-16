"""Offline HF evidence. Read retained RAM layers, never run guests.

Print only identifiers, counts and sizes. Guest inode decoding is specific to
the measured 8 GiB HF guest. Raw RAM counts also support 16 GiB LSMT layers.
"""
import csv
from datetime import datetime
from hashlib import sha256
import json
import mmap
from pathlib import Path
import re
import stat
from struct import unpack_from, pack
import sys

from evaluation.rollout.events import check
from ..audit import audit_batch
from ..plan import ARTIFACTS

ROOT = ARTIFACTS / 'ablation/fair-1215'
GUEST = '8cd56728cdd7d54385eecebc1b3f1190d287ccc1c8081874fbdc6a363bb5096b'
PAGE = 4096
WEIGHT_SIZE = 267832558
FILES = {'source': 34681, 'copy': 98314}
# 64-byte struct page, in the RAM-image ranges occupied by these files only.
# Check __folio_index for every match and mapping pointers for every live page.
METADATA_START = 2063872


def model():
    workloads = ARTIFACTS.parent / 'workloads'
    spec = json.loads((workloads / 'tasks/hf-model-inference/manifest.json').read_bytes())
    item, = [x for x in spec['execution']['static_inputs'] if x['destination'].endswith('/model.safetensors')]
    content = (workloads / '.artifacts/public' / item['cache_key']).read_bytes()
    check(len(content) == WEIGHT_SIZE and sha256(content).hexdigest() == item['sha256'], 'wrong HF input')
    pages = {content[j*PAGE:(j+1)*PAGE]: j for j in range(len(content)//PAGE)}
    check(len(pages) == WEIGHT_SIZE//PAGE and bytes(PAGE) not in pages, 'ambiguous HF pages')
    return pages


def memory_index(mem):
    """Map RAM page numbers to payload pages. Segment lengths use 512 B sectors."""
    return _memory_layout(mem)[0]


def _memory_layout(mem, *, memory_mib=8192):
    """Keep sparse ZERO overrides separate from both inherited holes and stored zeros."""
    trailer = len(mem) - PAGE
    check(mem[:8] == mem[trailer:trailer+8] == b'LSMT\0\1\2\0', 'expected LSMT header/trailer')
    offset, count, size = unpack_from('<QQQ', mem, trailer + 32)
    check(memory_mib in (8192, 16384) and size == memory_mib << 20
          and offset + 16*count == trailer and offset % PAGE == 0, 'wrong RAM layer')
    pages = {}
    previous_end = 0
    written = 0
    zero_sectors = 0
    zero_end = 0
    for pos in range(offset, trailer, 16):
        lo, hi = unpack_from('<QQ', mem, pos)
        start, length = lo & ((1 << 50) - 1), lo >> 50
        if start == (1 << 50) - 1 and not length:
            continue
        end = start + length
        check(previous_end <= start < end <= size//512, 'invalid RAM segment')
        previous_end = end
        if hi & (1 << 55):  # Explicit ZERO record, no bytes stored.
            # Adjacent extents may divide a page. Disjoint fragments in
            # different pages must never add up to a reported ZERO page.
            check(start == zero_end or (start % 8 == 0 and zero_end % 8 == 0), 'partial ZERO page')
            zero_end = end
            zero_sectors += length
            continue
        physical = hi & ((1 << 55) - 1)
        check(physical % 8 == start % 8 and 8 <= physical < physical + length <= offset//512,
              'bad RAM payload offset')
        written += length * 512
        # LSMT can split a page across adjacent 16,383-sector extents.
        for page in range(start//8, (end+7)//8):
            sector_page = physical//8 + page - start//8
            check(pages.setdefault(page, sector_page) == sector_page, 'split page not contiguous')
    check(written == offset - PAGE == len(pages)*PAGE and len(set(pages.values())) == len(pages),
          'RAM payload is not dense')
    check(zero_end % 8 == 0 and zero_sectors % 8 == 0, 'partial ZERO page')
    return pages, zero_sectors // 8


def inodes(mem, pages, expected, *, modes=None):
    """Read the measured guest's ext4 inodes and embedded address_space counters."""
    inverse = {disk: ram for ram, disk in pages.items()}
    marker = pack('<Q', WEIGHT_SIZE)
    result = {}
    pos = -1
    while (pos := mem.find(marker, pos + 1)) >= 0:
        if pos % 8 or pos//PAGE not in inverse:
            continue
        base = inverse[pos//PAGE]*PAGE + pos % PAGE - 80  # offsetof(inode, i_size)

        def field(offset, fmt='Q'):
            page, within = divmod(base + offset, PAGE)
            if page not in pages:
                return None
            return unpack_from('<' + fmt, mem, pages[page]*PAGE + within)[0]

        ino = field(64)
        if (ino not in expected or field(0, 'H') != (modes[ino] if modes else 0o100444)
                or field(72, 'I') != 1):
            continue
        mapping, host = field(48), field(368)
        if not host or mapping != host + 368:  # i_mapping == &inode.i_data
            continue
        ordinary, shared = field(368+88), field(368+96)
        check(ino not in result and ordinary is not None and shared is not None, 'invalid model inode')
        result[ino] = mapping, ordinary, shared
    check(set(result) == set(expected) and len({s[0] for s in result.values()}) == len(expected),
          'missing or ambiguous model inode')
    return result


def recorded_layer(runtime, snapshot):
    """AgentENV's POSIX catalog lists RAM layers bottom-up, independently of disk layers."""
    item = snapshot['ram_layers'][-1]
    digest = item['digest']
    check(re.fullmatch(r'sha256:[a-f0-9]{64}', digest), 'invalid RAM layer digest')
    path = (runtime / 'service/snapshot-store/repository/managed-layers'
            / (digest.replace(':', '_') + '.overlaybd.commit'))
    check(not path.is_symlink() and path.stat().st_size == item['size'], 'wrong RAM layer size')
    return path


def inspect_layer(path, weights, copied=False, *, identities=None, memory_mib=8192):
    """Only the historical CLI supplies 'copied'. New receipts supply per-cut guest stat evidence.

    With no guest layout (A), count stored pages and zero pages only. For S/C a
    matching byte string alone is insufficient evidence of an active weight page.
    """
    legacy = identities is None
    check(memory_mib == 8192 or (weights is None and identities == {}),
          'guest inode layout requires the 8 GiB HF guest')
    if legacy:
        identities = {k: dict(inode=v, mode=0o100444) for k, v in FILES.items() if copied or k == 'source'}
    expected = {record['inode']: record['mode'] for record in identities.values()}
    check(len(expected) == len(identities) and all(
        type(ino) is int and ino > 0 and stat.S_ISREG(mode) for ino, mode in expected.items()),
        'invalid or aliased guest file identities')
    with path.open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mem:
        digest = sha256(mem).hexdigest()
        check(path.name == f'sha256_{digest}.overlaybd.commit', 'changed RAM layer')
        pages, explicit_zeros = _memory_layout(mem, memory_mib=memory_mib)
        files = inodes(mem, pages, expected, modes=expected) if expected else {}
        live = {entry[0]: set() for entry in files.values()}
        unused = zeros = unmatched = 0
        zero = bytes(PAGE)
        for ram, disk in pages.items():
            chunk = mem[disk*PAGE:(disk+1)*PAGE]
            if chunk == zero:
                zeros += 1
                continue
            if weights is None:
                continue
            index = weights.get(chunk)
            if index is None:
                continue
            if not legacy and METADATA_START + ram//64 not in pages:
                unmatched += 1
                continue
            meta = pages[METADATA_START + ram//64]*PAGE + (ram % 64)*64
            mapping, saved_index, _, refcount = unpack_from('<QQQ4xi', mem, meta + 24)
            if not legacy and (saved_index != index or mapping not in live and (mapping or refcount)):
                # External transfers can leave matching bytes in unrelated guest buffers.
                unmatched += 1
                continue
            check(saved_index == index, 'guest page metadata disagrees with file offset')
            if not mapping and not refcount:
                unused += 1
                continue
            check(mapping in live and refcount > 0 and index not in live[mapping],
                  'unexpected guest file mapping')
            live[mapping].add(index)
        out = dict(layer_sha256=digest, payload_pages=len(pages), zero_payload_pages=zeros,
                   weight_pages_released_with_content=unused if weights is not None else None)
        if not legacy:
            out['zero_record_pages'] = explicit_zeros
            out['weight_pages_unattributed'] = unmatched if weights is not None else None
        for role in FILES:
            ino = identities.get(role, {}).get('inode')
            address, regular, shared = files.get(ino, (None, None, None))
            matches = len(live[address]) if address else None
            if legacy and copied:
                check(regular == matches + 1 and matches + shared == len(weights),
                      'cache counters do not match full pages and the partial tail')
            if not legacy and address:
                check(matches <= regular and matches + shared <= len(weights)
                      and regular + shared <= len(weights) + 1, 'inconsistent model cache counters')
            out.update({role+'_regular': regular, role+'_shared': shared, role+'_live_matches': matches})
        return out


def capture_layers(runtime, snaps):
    log = (runtime / 'server.log').read_text().splitlines()
    folder = runtime / 'service/snapshot-store/repository/managed-layers'
    layers = list(folder.glob('*.overlaybd.commit'))
    check(len(layers) == len(snaps), 'unexpected retained RAM layers')
    lines = [re.sub(r'\x1b\[[0-9;]*[mK]', '', s) for s in log
             if 'capturing sandbox snapshot' in s or 'snapshot captured' in s]
    check(len(lines) == 2*len(snaps), 'missing capture window')
    aliases = {}  # Receipts use vm-N instead of the runtime UUID.
    for event, a, b in zip(snaps, lines[::2], lines[1::2], strict=True):
        source = a.split('sandbox_id=')[-1].split()[0]
        check('capturing sandbox snapshot' in a and 'snapshot captured' in b
              and 'sandbox_id=' + source in b and aliases.setdefault(event['sandbox_id'], source) == source
              and len(set(aliases.values())) == len(aliases), 'ambiguous capture order')
        begin, end = (datetime.fromisoformat(line.split()[0]).timestamp() for line in (a, b))
        layer, = [p for p in layers if begin <= p.stat().st_mtime <= end]
        layers.remove(layer)
        yield layer


def observations(run, weights):
    receipt = ROOT / run['receipt']
    r = json.loads(receipt.read_bytes())
    runtime = Path(r['runtime'])
    devices = (runtime / 'service/logs/ublk-daemon.log').read_text().splitlines()
    samples = [json.loads(line) for line in (receipt.parent / 'monitor/host-timeseries.jsonl').read_bytes().splitlines()]
    events = sorted(r['events'], key=lambda e: e['start_ns'])
    snaps = [e for e in events if e['kind'] == 'SNAPSHOT']
    pids = {vm['sandbox_id']: vm['pid'] for vm in r['evidence']['vms']}
    native = run['variant'] in ('S', 'C')
    if native:
        check(r['guest_kernel_sha256'] == GUEST, 'unexpected kernel layout')
        paths = list(capture_layers(runtime, snaps))

    def near(ns, after):
        target = r['rollout_start_monotonic_ns'] + ns
        if after:
            return next(x for x in samples if x['monotonic_ns'] >= target)
        return next(x for x in reversed(samples) if x['monotonic_ns'] <= target)

    for index, event in enumerate(snaps):
        sid = event['snapshot_id']
        children = [e for e in events if e['kind'] == 'FORK' and e['snapshot_id'] == sid]
        retire, = [e for e in events if e['kind'] == 'RETIRE' and e['sandbox_id'] == event['sandbox_id']]
        ready = max(e['end_ns'] for e in children)
        relevant = [line for line in devices if f'/{sid}/memory/image.json' in line]
        created = sum('creating raw overlaybd device' in line for line in relevant)
        restored = sum('envd-ready' in line for line in relevant)
        check(created == 1 and restored == len(children), 'memory device log mismatch')
        start = near(event['start_ns'], False)
        saved, resumed = near(event['end_ns'], True), near(ready, True)
        pid = pids[event['sandbox_id']]
        key, = [k for k, v in start['cpu']['processes'].items()
                if k.startswith(str(pid) + ':') and v['category'] == 'vmm']
        check(key in saved['cpu']['processes'], 'parent VMM changed on capture')
        row = {k: run[k] for k in ('batch', 'scenario', 'variant', 'round', 'run_id', 'receipt')}
        row.update(cut=f"{event['branch_id'].removeprefix('g0-')}@{event['turn_id']}",
                   snapshot_id=sid, children=restored, memory_devices=created, parent_vmm=key,
                   parent_retire_start_ns=retire['start_ns'], parent_retire_end_ns=retire['end_ns'],
                   first_restore_start_ns=children[0]['start_ns'], last_restore_end_ns=ready,
                   same_parent_after_save=True, parent_after_restore=key in resumed['cpu']['processes'])
        for phase, sample in [('before', start), ('saved', saved), ('restored', resumed)]:
            row[phase+'_current'] = sample['memory_current']
            row[phase+'_anon'] = sample['memory_stat']['anon']
            row[phase+'_file'] = sample['memory_stat']['file']
        if native:
            row['installed_pages'] = event['dax']['capture']['installed_pages']
            row.update(inspect_layer(paths[index], weights, run['scenario'] == 'hf-bpo' or index > 0))
        yield row


def main():
    runs = audit_batch(ROOT)
    weights = model()
    rows = [row for run in runs if run['scenario'] in ('hf-bpo', 'hf-tvcache')
            and run['variant'] in ('A', 'S', 'C') for row in observations(run, weights)]
    check(len(rows) == 24, 'incomplete HF observations')
    writer = csv.DictWriter(sys.stdout, fieldnames=list(max(rows, key=len)), lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)


if __name__ == '__main__':
    main()
