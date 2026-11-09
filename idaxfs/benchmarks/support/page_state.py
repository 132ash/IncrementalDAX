"""Observe page-table residency without faulting or reading mapped data."""
import os
import struct

PAGE = 4096
PRESENT = 1 << 63
PFN = (1 << 55) - 1


def read(mappings):
    entries = []
    with open('/proc/self/pagemap', 'rb', buffering=0) as stream:
        for address, length in mappings:
            if address % PAGE or length % PAGE:
                raise ValueError('pagemap observation requires page-aligned mappings')
            data = os.pread(stream.fileno(), length // PAGE * 8, address // PAGE * 8)
            if len(data) != length // PAGE * 8:
                raise RuntimeError('short pagemap observation')
            entries.extend(value[0] for value in struct.iter_unpack('Q', data))
    return entries


def compare(before, after, changed=None):
    if len(before) != len(after):
        raise ValueError('mapping length changed during checkpoint')

    def count(indices):
        pairs = [(before[index], after[index]) for index in indices]
        return dict(pages=len(pairs),
            present_before=sum(bool(a & PRESENT) for a, _ in pairs),
            present_after=sum(bool(b & PRESENT) for _, b in pairs),
            retained_pfns=sum(bool(a & b & PRESENT) and (a & PFN) == (b & PFN) for a, b in pairs),
            changed_pfns=sum(bool(a & b & PRESENT) and (a & PFN) != (b & PFN) for a, b in pairs),
            missing_after=sum(not bool(b & PRESENT) for _, b in pairs),
            newly_present=sum(not bool(a & PRESENT) and bool(b & PRESENT) for a, b in pairs))

    result = count(range(len(before)))
    if changed is not None:
        changed = set(changed)
        if not all(type(index) is int and 0 <= index < len(before) for index in changed):
            raise ValueError('changed page outside mapping')
        result['changed_range'] = count(changed)
        result['unchanged_range'] = count(set(range(len(before))) - changed)
    return result
