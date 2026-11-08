#!/usr/bin/env python3
"""Extract write-transition mechanism counts, sampled stacks and allocation provenance."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]


def samples(directory):
    for path in sorted(directory.glob('*/*.json')):
        sample = json.loads(path.read_text())
        if 'systems' in sample:
            assert sample['result'] == 'PASS', path
            yield str(path.relative_to(ROOT)), sample['systems'][0]['rounds'][0]


def save(directory, name, value):
    (directory / name).write_text(json.dumps(value, indent=2) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=ROOT / 'results/current')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root, out = args.results.resolve(), args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    mechanisms = []
    for source, row in samples(root / 'mechanisms'):
        diag = row['write_diagnostic']
        mechanisms.append(dict(source=source, **{key: diag[key] for key in (
            'options', 'application_tracepoint_counts', 'mechanism_calls',
            'transition_before', 'transition_delta') if key in diag}))
    save(out, 'mechanisms.json', mechanisms)

    for source, row in samples(root / 'profile'):
        diag = row['write_diagnostic']
        symbols = diag['symbols']['symbols']
        categories, leaves = Counter(), Counter()
        for stack in diag['profile']['stacks']:
            names = [symbols.get(ip, {}).get('symbol', 'unresolved') for ip in stack['ips']]
            count = stack['count']
            leaves[names[0]] += count
            if any(name in names for name in ('replace_file_pages', 'mapping_replace_file_page_from')):
                category = 'pte'
            elif 'update_locked_source' in names:
                category = 'fill_publish'
            else:
                category = 'other'
            categories[category] += count
        save(out, 'profile.json', dict(source=source, classification=categories,
            leaf_counts=leaves, profile=diag['profile'], symbols=diag['symbols']))

    for source, row in samples(root / 'allocations'):
        trace = row['write_diagnostic']['allocation_trace']
        header = re.search(r'entries-in-buffer/entries-written: (\d+)/(\d+)', trace)
        assert header and header[1] == header[2], 'incomplete allocation trace'
        blocks = re.findall(r'(kmalloc|kmem_cache_alloc|mm_page_alloc): ([^\n]+)\n'
                            r'[^\n]*<stack trace>\n((?: => [^\n]+\n)+)', trace)
        calls, categories, stacks = Counter(), Counter(), {}
        for event, fields, stack in blocks:
            site = re.search(r'call_site=(\S+)', fields)
            call = site[1] if site else event
            calls[call] += 1
            stacks.setdefault(call, stack.strip().splitlines())
            if any(name in stack for name in ('cached_first_write', 'update_locked_source',
                                              'dax_idax_transition', 'idax_track_prepared')):
                category = 'idax_conversion'
            elif 'generic_update_time' in stack:
                category = 'ext4_timestamp_journal'
            else:
                category = 'trace_setup_teardown'
            categories[category] += 1
        assert len(blocks) * 2 == int(header[1]), 'unparsed trace records'
        categories.setdefault('idax_conversion', 0)
        save(out, 'allocations.json', dict(source=source, trace_records=int(header[1]),
            allocation_events=len(blocks), categories=categories, call_sites=calls,
            example_stacks=stacks))


if __name__ == '__main__':
    main()
