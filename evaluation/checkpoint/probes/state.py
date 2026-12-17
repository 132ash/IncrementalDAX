"""Track file versions along actual snapshot edges, never across cold roots."""
from collections import Counter, defaultdict
from .stream import PAGE, RECORD


class State:
    def __init__(self, parent=None):
        self.turn = parent.turn if parent else 0
        self.cache = parent.cache.copy() if parent else {}
        self.inherited = parent.writes if parent else {}
        self.writes = self.inherited.copy()
        self.source = None
        self.seen = {}
        self.observed = set()
        self.invalid = set()
        self.shared_writes = set()
        self.new = set()
        self.truncated = set()
        self.stats_by_event = defaultdict(Counter)
        self.phase, self.eid = 'CONTROL', None

    def private(self, file):
        pages = self.writes.get(file)
        if pages is None:
            self.writes[file] = pages = {}
        elif pages is self.inherited.get(file):
            self.writes[file] = pages = pages.copy()
        return pages

    def feed(self, raw, decision):
        ev = self.stats_by_event[self.eid]
        tool = self.phase == 'TOOL'
        for off, length, ino, gen, extra, tag in RECORD.iter_unpack(raw):
            kind = chr(tag)
            file = ino, gen
            ev[kind] += 1
            if kind in ('+', '-', 'U'):
                for i in range(length):
                    k = ino, gen, off + i
                    if self.seen.pop(k, None):
                        self.invalid.add(k)
                        self.observed.discard(k)
                        ev['demand_lost'] += 1
                    if kind == '+':
                        self.cache[k] = extra + i
                    else:
                        self.cache.pop(k, None)
                continue
            if kind == 'D':
                ev[f'dax{extra}_bytes'] += length
                continue
            if kind in ('H', 'X', 'T', 'N'):
                if kind == 'N':
                    self.new.add(file)
                    self.truncated.discard(file)
                elif kind == 'T':
                    self.truncated.add(file)
                    self.new.discard(file)
                # Conservatively invalidate the entire file on truncate/fallocate.
                for index in self.writes.pop(file, ()):
                    self.seen.pop((ino, gen, index), None)
                continue
            if kind == 'L':
                ev['replace_rename' if extra else 'rename'] += 1
                continue
            if kind == 'P':
                if tool:
                    self.shared_writes.add((ino, gen, off))
                self.private(file).pop(off, None)
                self.seen.pop((ino, gen, off), None)
                continue
            if kind not in ('R', 'W', 'F'):
                continue
            if kind == 'F':
                off, length = off * PAGE, PAGE
            else:
                ev[kind+'_bytes'] += length
            if off + length >= 1 << 60:
                raise ValueError('invalid read/write position')
            if tool and kind == 'W':
                label = ('new' if file in self.new else 'truncated' if file in self.truncated
                         else 'other')
                ev[label+'_bytes'] += length
            if kind != 'W' and (not tool or file not in self.inherited or (kind == 'R' and extra)):
                continue
            current = self.private(file) if kind == 'W' else self.writes.get(file, {})
            old = self.inherited.get(file, {})
            for page in range(off//PAGE, (off+length+PAGE-1)//PAGE):
                key = ino, gen, page
                origin = old.get(page)
                inherited = origin and origin == current.get(page)
                if kind == 'W':
                    full = off <= page*PAGE and off+length >= (page+1)*PAGE
                    if inherited and tool and full and file not in self.truncated:
                        if self.source.resolve(key, nonzero=True):
                            ev['overwrite_bytes'] += PAGE
                    self.seen.pop(key, None)
                    if tool:
                        current[page] = self.eid
                    else:
                        current.pop(page, None)
                elif inherited:
                    ev['inherited_'+kind] += 1
                    if key not in self.observed:
                        self.observed.add(key)
                        src = self.source.resolve(key)
                        if src:
                            version = (origin, *key)
                            self.seen[key] = version, src
                            decision(version, src, kind)
                            ev['eligible'] += 1
                    elif key in self.seen:
                        decision(*self.seen[key], kind)

    def requested(self):
        return {v[0]: self.cache[k] for k, v in self.seen.items() if k in self.cache}
