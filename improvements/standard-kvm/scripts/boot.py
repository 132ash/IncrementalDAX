"""Recompute the cold boot table from the split run. No raw identifiers leave rows()."""

import bisect
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zlib


BUILDS = {'A': 'fair/upstream', 'C': 'standard-kvm-tuned/integrated'}
OPTIONS = ('FTRACE FUNCTION_TRACER DYNAMIC_FTRACE EVENT_TRACING TRACING TRACEPOINTS '
           'KPROBES KALLSYMS KALLSYMS_ALL DEFERRED_STRUCT_PAGE_INIT').split()
MARKS = ('linux delay smp_free smp_start smp_done mem devtmpfs clock pci keys serial '
         'blk i8042 atkbd vda free protect init vdb').split()
WEAK_CHECK = ('test_for_valid_rec', 'get_symbol_pos', 'get_symbol_offset',
              'kallsyms_expand_symbol.constprop.0')
LINE = re.compile(r'\(\s*(\d+)\)\s+\[\d+\]\s+\S+\s+(\d+)\.(\d{6}): (.+)')
SAMPLE = re.compile(r'kvm_exit: vcpu \d+ reason (EXTERNAL_INTERRUPT|PREEMPTION_TIMER) rip (0x\w+)')


def kernel(row, image, digest):
    raw = image.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Guest image does not match result.json')
    options = zlib.decompress(raw.split(b'IKCFG_ST', 1)[1], 31).decode().splitlines()
    row['kernel_bytes'] = len(raw)
    for option in ('HZ', 'SERIAL_8250_RUNTIME_UARTS'):
        row['CONFIG_' + option] = next((int(v.split('=')[1]) for v in options
                                         if v.startswith('CONFIG_' + option + '=')), None)
    for key in OPTIONS:
        row['CONFIG_' + key] = 'y' if f'CONFIG_{key}=y' in options else 'n'

    # Use explicit sizes. An address in an unmapped gap has no symbol.
    nm = subprocess.check_output(['nm', '-n', '-S', image], text=True)
    text, labels = {}, {}
    for line in nm.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[2] in 'tTwW':
            text[int(parts[0], 16)] = (int(parts[1], 16), parts[3])
        if parts and parts[-1].startswith(('__start_', '__stop_')):
            labels[parts[-1]] = int(parts[0], 16)
    for table in ('ftrace_eval_maps', 'ftrace_events', 'mcount_loc'):
        row[table + '_slots'] = (labels.get('__stop_' + table, 0)
                                 - labels.get('__start_' + table, 0)) // 8
    return text


def window(row, key, times):
    row[key + '_count'] = len(times)
    row[key + '_first_ms'] = min(times) if times else None
    row[key + '_last_ms'] = max(times) if times else None


def boot(row, path, result, text, slide):
    start, = [e for e in result['events'] if e['kind'] == 'START']
    origin = result['rollout_start_monotonic_ns'] + start['start_ns']
    life = result['lifecycle'][0]
    end = life['start_request_ns']
    expected = result['evidence']['vms'][0]
    if start['sandbox_id'] != expected['sandbox_id']:
        raise ValueError('Cold VM mismatch')
    trace = path.read_text()
    saved, written = re.search(r'entries-in-buffer/entries-written: (\d+)/(\d+)', trace).groups()
    if saved != written:
        raise ValueError('Incomplete boot trace')

    # Trace time is host monotonic. Separate the first VMM from restored descendants.
    cold = execute = cpuid = None
    serial, ssl, tokio, vmm, samples = [], [], [], [], []
    for line in trace.splitlines():
        match = LINE.search(line)
        if not match:
            continue
        tgid, sec, usec, event = match.groups()
        ns = int(sec) * 10**9 + int(usec) * 1000 - origin
        if event.startswith('sys_openat(') and '/ssl/' in event and 0 <= ns <= end:
            ssl.append(ns)
            if 'tokio-rt-worker-' in line:
                tokio.append(ns)
        if cold is None and event.startswith('sched_process_exec:') and '/firecracker ' in event:
            cold, execute = tgid, ns
        if tgid != cold:
            continue
        if event.startswith('sys_ioctl(') and 'cmd: 0xae01,' in event:
            vmm.append(ns)
        if event.startswith('kvm_pio: pio_write at 0x3f8 '):
            serial.append(ns)
        if cpuid is None and event.startswith('kvm_exit:') and 'reason CPUID ' in event:
            cpuid = ns
        if ns <= end and (hit := SAMPLE.match(event)):
            samples.append((ns, int(hit[2], 16) - slide))
    if int(cold) != expected['pid']:
        raise ValueError('Wrong VMM in trace')
    create, = vmm
    if cpuid is None or not serial or not 0 <= execute <= create <= cpuid <= serial[0] <= end:
        raise ValueError('Invalid START / VMM trace order')

    def ms(ns):
        return round(ns / 10**6, 3)

    row.update(start_ms=ms(start['elapsed_ns']), request_ms=ms(end),
               prepare_ms=ms(life['start_prepare_ns']), exec_ms=ms(execute), create_vm_ms=ms(create),
               first_cpuid_ms=ms(cpuid), exec_to_create_ms=ms(create - execute),
               create_to_cpuid_ms=ms(cpuid - create), cpuid_to_serial_ms=ms(serial[0] - cpuid))
    window(row, 'serial', [ms(t) for t in serial])
    window(row, 'request_serial', [ms(t) for t in serial if t <= end])
    row['serial_span_ms'] = ms(max(t for t in serial if t <= end) - serial[0])
    row['last_serial_to_response_ms'] = ms(end - max(t for t in serial if t <= end))
    window(row, 'request_ssl', [ms(t) for t in ssl])
    window(row, 'request_tokio_ssl', [ms(t) for t in tokio])
    window(row, 'exec_to_create_ssl', [ms(t) for t in ssl if execute <= t <= create])

    # Guest RIP samples use the first CPUID exit as zero. The windows can overlap.
    addresses = sorted(text)
    hits = []
    for ns, pc in samples:
        i = bisect.bisect_right(addresses, pc) - 1
        if i >= 0:
            size, name = text[addresses[i]]
            if pc - addresses[i] < size:
                hits.append((ms(ns - cpuid), name))
    row.update(request_irq_timer_samples=len(samples), mapped_samples=len(hits))
    for label in ('trace_event_update_all', *WEAK_CHECK, 'io_serial_in', 'io_serial_out',
                  'memmap_init_range', 'deferred_init_memmap_chunk'):
        row[label.split('.')[0] + '_samples'] = sum(name == label for _, name in hits)
    window(row, 'cpuid_trace_eval', [t for t, name in hits if name == 'trace_event_update_all'])
    window(row, 'cpuid_weak_check', [t for t, name in hits if name in WEAK_CHECK])


def rows(root: Path) -> list[dict]:
    output = []
    for arm, build in BUILDS.items():
        row = {'arm': arm}
        files = root / arm / 'files'
        for case in ('write', 'random'):
            result = json.loads((files / case / 'result.json').read_text())
            timed = json.loads((files / case / 'timing.json').read_text())['writer']['write']
            if result['status'] != 'PASS' or 'init' not in timed['milestones']:
                raise ValueError('Missing successful boot with guest milestones')
            for key in MARKS:
                us = timed['milestones'].get(key)
                row[f'{case}_{key}_ms'] = int(us) / 1000 if us is not None else None
            if case == 'random':
                image = Path('IDAX_sandbox/build') / build / 'kernel/vmlinux'
                text = kernel(row, image, result['guest_kernel_sha256'])
                boot(row, root / 'meta' / f'{arm}-random.boot', result, text, timed['slide'])
        output.append(row)
    return output
