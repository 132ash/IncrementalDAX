"""Incremental runtime view. Full serialization is explicit, for a new guest.

The parent keeps its immutable base extents and replaces only changed pages.
Checkpoint updates never expand or scan the base. Export walks extents and
sorted overrides, not every logical page, and can run after the parent resumes.
"""
from bisect import bisect_right

PAGE = 4096
PENDING = (1 << 64) - 1


class RuntimeTable:
    def __init__(self, table):
        self.length = table['length']
        self.generation = table['generation']
        self.base = [dict(e) for e in table['extents']]
        self.starts = [e['logical'] for e in self.base]
        self.overrides = {}
        end = 0
        for e in self.base:
            if e['logical'] != end or e['length'] <= 0 or e['length'] % PAGE:
                raise ValueError('invalid base coverage')
            end += e['length']
        if end != self.length:
            raise ValueError('incomplete base')

    def lookup(self, logical):
        page = logical // PAGE * PAGE
        e = self.overrides.get(page)
        if e is None:
            if not 0 <= logical < self.length:
                raise ValueError('outside view')
            e = self.base[bisect_right(self.starts, logical) - 1]
        return dict(e, logical=page, offset=e['offset'] + page - e['logical'], length=PAGE)

    def apply(self, delta):
        if delta['length'] != self.length or delta['generation'] < self.generation:
            raise ValueError('stale or mismatched delta')
        extents = delta['extents']
        if delta.get('compact_extents'):
            extents = [dict(zip(('logical', 'offset', 'length', 'binding', 'generation'), e)) for e in extents]
        end = 0
        for e in extents:
            if (e['logical'] < end or e['length'] <= 0 or
                    (e['logical'] | e['offset'] | e['length']) % PAGE or
                    e['logical'] + e['length'] > self.length):
                raise ValueError('invalid delta range')
            end = e['logical'] + e['length']
            if delta['generation'] == self.generation:
                for off in range(0, e['length'], PAGE):
                    if self.lookup(e['logical'] + off) != dict(
                            e, logical=e['logical'] + off, offset=e['offset'] + off, length=PAGE):
                        raise ValueError('conflicting generation retry')
        # Only delta pages are visited. Validation precedes any mutation.
        for e in extents:
            for off in range(0, e['length'], PAGE):
                self.overrides[e['logical'] + off] = dict(
                    e, logical=e['logical'] + off, offset=e['offset'] + off, length=PAGE)
        self.generation = delta['generation']

    def export(self):
        result = []

        def append(e):
            if result:
                last = result[-1]
                if (e['binding'] != PENDING and last['logical'] + last['length'] == e['logical']
                        and last['offset'] + last['length'] == e['offset']
                        and (last['binding'], last['generation']) == (e['binding'], e['generation'])):
                    last['length'] += e['length']
                    return
            result.append(dict(e))

        changes = iter(sorted(self.overrides.values(), key=lambda e: e['logical']))
        change = next(changes, None)
        for base in self.base:
            pos, end = base['logical'], base['logical'] + base['length']
            while change is not None and change['logical'] < end:
                if pos < change['logical']:
                    append(dict(base, logical=pos, offset=base['offset'] + pos - base['logical'],
                                length=change['logical'] - pos))
                append(change)
                pos = change['logical'] + change['length']
                change = next(changes, None)
            if pos < end:
                append(dict(base, logical=pos, offset=base['offset'] + pos - base['logical'], length=end - pos))
        return dict(length=self.length, generation=self.generation, extents=result)
