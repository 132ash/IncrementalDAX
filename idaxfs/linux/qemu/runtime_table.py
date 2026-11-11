"""Incremental runtime view. Full serialization is explicit, for a new guest.

The parent keeps its immutable base extents and replaces only changed pages.
Checkpoint updates never expand or scan the base. Export walks extents and
sorted overrides, not every logical page, and can run after the parent resumes.
"""
from bisect import bisect_right

PAGE = 4096
PENDING = (1 << 64) - 1


def extent_rows(table):
    for e in table['extents']:
        if table.get('compact_extents'):
            if len(e) not in (5, 6) or (len(e) == 6 and e[5] not in (0, 1)):
                raise ValueError('invalid compact runtime range')
            row = dict(zip(('logical', 'offset', 'length', 'binding', 'generation'), e))
            if len(e) == 6 and e[5]:
                row['repeat'] = True
            yield row
        else:
            yield e


def slice_extent(e, logical, length):
    return dict(e, logical=logical, length=length,
                offset=e['offset'] + (0 if e.get('repeat') else logical - e['logical']))


class RuntimeTable:
    def __init__(self, table):
        if table.get('range_version', 1) not in (1, 2):
            raise ValueError('unsupported runtime range version')
        self.length = table['length']
        self.generation = table['generation']
        self.base = [dict(e) for e in extent_rows(table)]
        self.starts = [e['logical'] for e in self.base]
        self.overrides = {}
        end = 0
        for e in self.base:
            if (e['logical'] != end or e['length'] <= 0 or
                    (e['offset'] | e['length']) % PAGE or e.get('repeat', False) not in (False, True)):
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
        return slice_extent(e, page, PAGE)

    def apply(self, delta):
        if delta['length'] != self.length or delta['generation'] < self.generation:
            raise ValueError('stale or mismatched delta')
        extents = list(extent_rows(delta))
        end = 0
        for e in extents:
            if (e.get('repeat') or e['logical'] < end or e['length'] <= 0 or
                    (e['logical'] | e['offset'] | e['length']) % PAGE or
                    e['logical'] + e['length'] > self.length):
                raise ValueError('invalid delta range')
            end = e['logical'] + e['length']
            if delta['generation'] == self.generation:
                for off in range(0, e['length'], PAGE):
                    if self.lookup(e['logical'] + off) != slice_extent(e, e['logical'] + off, PAGE):
                        raise ValueError('conflicting generation retry')
        # Only delta pages are visited. Validation precedes any mutation.
        for e in extents:
            for off in range(0, e['length'], PAGE):
                self.overrides[e['logical'] + off] = slice_extent(e, e['logical'] + off, PAGE)
        self.generation = delta['generation']

    def export(self):
        result = []

        def append(e):
            if result:
                last = result[-1]
                if (e['binding'] != PENDING and last['logical'] + last['length'] == e['logical']
                        and bool(last.get('repeat')) == bool(e.get('repeat'))
                        and last['offset'] + (0 if last.get('repeat') else last['length']) == e['offset']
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
                    append(slice_extent(base, pos, change['logical'] - pos))
                append(change)
                pos = change['logical'] + change['length']
                change = next(changes, None)
            if pos < end:
                append(slice_extent(base, pos, end - pos))
        table = dict(length=self.length, generation=self.generation, extents=result)
        if any(e.get('repeat') for e in result):
            table['range_version'] = 2
        return table
