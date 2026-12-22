"""Writer vCPU exit windows from tests/split.py. Emit only aggregate counts and times."""

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import subprocess


BUILDS = {'A': 'fair/upstream', 'C': 'standard-kvm-tuned/integrated'}
SYMBOLS = {'copy_folio_from_iter_atomic': 'copy', 'fault_in_readable': 'fault_in'}
LINE = re.compile(r'\s*fc_vcpu (\d+)-(\d+)\s+\(\s*(\d+)\)\s+\[\d+\]\s+\S+\s+'
                  r'(\d+)\.(\d{6}): (kvm_\w+): (.+)')
MARK = re.compile(r'func 4f49440([1-4]) idx 0 ')
EXIT = re.compile(r'reason (\w+) rip (0x\w+) info1 (0x\w+) ')
FAULT = re.compile(r'rip (0x\w+) address (0x\w+) error_code (0x\w+)')


def check(condition, message):
    if not condition:
        raise ValueError(message)


def symbols(image, digest):
    check(hashlib.sha256(image.read_bytes()).hexdigest() == digest, 'Kernel mismatch')
    ranges = {}
    for line in subprocess.check_output(['nm', '-nS', image], text=True).splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[2] in 'Tt' and fields[3] in SYMBOLS:
            start, size = (int(v, 16) for v in fields[:2])
            name = SYMBOLS[fields[3]]
            check(size and name not in ranges, 'Ambiguous kernel symbol')
            ranges[name] = range(start, start + size)
    check(len(ranges) == len(SYMBOLS), 'Missing kernel symbol')
    return ranges


def windows(trace, pid):
    header = re.search(r'entries-in-buffer/entries-written: (\d+)/(\d+)', trace)
    lines = [s for s in trace.splitlines() if not s.startswith('#')]
    check(header and int(header[1]) == int(header[2]) == len(lines), 'Incomplete KVM trace')
    streams, marks, tids = defaultdict(list), {}, defaultdict(set)
    for line in lines:
        match = LINE.fullmatch(line)
        check(match and int(match[3]) == pid, 'Unexpected writer trace record')
        cpu, tid, _, sec, usec, name, data = match.groups()
        if name == 'kvm_cpuid' and (m := MARK.match(data)):
            check(m[1] not in marks, 'Repeated marker')
            marks[m[1]] = (cpu, len(streams[cpu]))
        if name != 'kvm_cpuid':
            prefix = f'vcpu {cpu}' + (', ' if name == 'kvm_entry' else ' ')
            check(data.startswith(prefix), 'Inconsistent vCPU')
            data = data.removeprefix(prefix)
        tids[cpu].add(tid)
        streams[cpu].append((int(sec) * 10**6 + int(usec), name, data))
    # CPUID 1 enables tracing. It is absent from the buffer. Stop at each
    # closing CPUID exit, before marker handling or the next guest entry.
    check(list(marks) == ['2', '3', '4'], 'Missing writer markers')
    cpu = marks['2'][0]
    check(len(tids[cpu]) == 1 and all(c == cpu for c, _ in marks.values()), 'Writer migrated')
    events = streams[cpu]
    end, resume, last = [i for _, i in marks.values()]
    check(end > 1 and resume == end + 3 and last > resume + 2, 'Unexpected marker order')
    for i in (end, resume, last):
        _, name, data = events[i - 1]
        check(name == 'kvm_exit' and data.startswith('reason CPUID '), 'Missing CPUID exit')
    check(events[end + 1][1] == 'kvm_entry', 'Missing entry between markers')
    return len(lines), int(cpu), events[:end], events[resume + 1:last]


def phase(events, ranges, slide):
    """Each exit–entry interval includes host scheduling and tracing overhead.

    A read here means a non-write (bit 1 clear), including instruction fetches.
    The guest RIP names the faulting instruction, not a file or a specific folio.
    ge10 counts exit intervals of at least 10 us. GFNs use 4 KiB guest frames.
    """
    check(all(a[0] <= b[0] for a, b in zip(events, events[1:])), 'Trace time reversed')
    counts, frames = Counter(), defaultdict(set)
    i = 0
    while i < len(events):
        check(events[i][1] == 'kvm_entry', 'Missing writer entry')
        if i == len(events) - 2:  # Final exit is the closing CPUID checked in windows().
            break
        check(i + 2 < len(events), 'Incomplete exit')
        start, name, data = events[i + 1]
        match = EXIT.match(data)
        check(name == 'kvm_exit' and match, 'Missing writer exit')
        reason, rip, info = match.groups()
        i += 2
        labels = ['exit']
        if reason == 'EPT_VIOLATION':
            _, name, data = events[i]
            fault = FAULT.fullmatch(data)
            check(name == 'kvm_page_fault' and fault and fault[1] == rip
                  and int(fault[3], 16) == int(info, 16), 'Unpaired EPT fault')
            i += 1
            pc = int(rip, 16) - slide
            origin = next((key for key, region in ranges.items() if pc in region), 'other')
            code = int(info, 16)
            access = 'write' if code & 2 else 'read'
            source = f'{origin}_{access}'
            frames[source].add(int(fault[2], 16) >> 12)
            labels += ['ept', origin, source]
            counts['fetch'] += bool(code & 4)
        elif reason == 'HLT':
            labels.append('hlt')
        check(i < len(events) and events[i][1] == 'kvm_entry', 'Exit without re-entry')
        us = events[i][0] - start
        for key in labels:
            counts[key] += 1
            counts[key + '_us'] += us
            counts[key + '_max_us'] = max(counts[key + '_max_us'], us)
            if us >= 10:
                counts[key + '_ge10_count'] += 1
                counts[key + '_ge10_us'] += us
    row = {'span_us': events[-1][0] - events[0][0]}
    for key in ('exit', 'hlt', 'ept', 'copy', 'copy_read', 'copy_write',
                'fault_in_read', 'fault_in_write', 'other_read', 'other_write'):
        for suffix in ('', '_us', '_max_us'):
            row[key + suffix] = counts[key + suffix]
        if key == 'ept' or key.endswith(('_read', '_write')):
            for suffix in ('_ge10_count', '_ge10_us'):
                row[key + suffix] = counts[key + suffix]
        if key.endswith(('_read', '_write')):
            row[key + '_gfns'] = len(frames[key])
    row['copy_or_fault_in_read_gfns'] = len(frames['copy_read'] | frames['fault_in_read'])
    row['fetch'] = counts['fetch']
    return row


def rows(root: Path) -> list[dict]:
    output = []
    for arm, build in BUILDS.items():
        digest = json.loads((root / arm / 'lock.json').read_text())['artifacts']['kernel']
        ranges = symbols(Path('IDAX_sandbox/build') / build / 'kernel/vmlinux', digest)
        for case in ('write', 'random'):
            files = root / arm / 'files' / case
            result = json.loads((files / 'result.json').read_text())
            check(result['status'] == 'PASS' and result['guest_kernel_sha256'] == digest,
                  'Invalid guest receipt')
            pid = result['evidence']['vms'][1]['pid']
            timed = json.loads((files / 'actions.json').read_text())['info']['writer']['write']
            trace = (root / 'meta' / f'{arm}-{case}.trace').read_text()
            entries, cpu, write, sync = windows(trace, pid)
            for stage, ns, events in [('pwrite', timed['io_ns'], write), ('fsync', timed['fsync_ns'], sync)]:
                metrics = phase(events, ranges, timed['slide'])
                if stage == 'pwrite':
                    # split_guest.h can also return zero for an unavailable _stext.
                    check(metrics['copy_read'] > 0, 'Unconfirmed guest symbol relocation')
                output.append(dict(arm=arm, case=case, stage=stage, vcpu=cpu, trace_entries=entries,
                                   guest_ns=ns, **metrics))
    return output
