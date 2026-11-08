"""Versioned logical membership; compact ranges and 64-page bitmaps."""
import copy

PAGE, BLOCK, FULL = 4096, 64 * 4096, (1 << 64) - 1


def require(ok, message):
    if not ok:
        raise ValueError(message)


def runs(logical, mask):
    while mask:
        first = (mask & -mask).bit_length() - 1
        shifted = mask >> first
        count = (shifted ^ (shifted + 1)).bit_length() - 1
        yield logical + first * PAGE, count * PAGE
        mask &= ~(((1 << count) - 1) << first)


def ranges(masks):
    result = []
    for logical, mask in sorted(masks.items()):
        for start, length in runs(logical, mask):
            if result and sum(result[-1]) == start:
                result[-1][1] += length
            else:
                result.append([start, length])
    return result


def encode(masks):
    contiguous, blocks = {}, []
    for logical, mask in sorted(masks.items()):
        if not mask:
            continue
        if len(list(runs(logical, mask))) == 1:
            contiguous[logical] = mask
        else:
            blocks.append([logical, mask])
    return dict(ranges=ranges(contiguous), blocks=blocks)


def decode(value, length):
    require(isinstance(value, dict) and set(value) == {'ranges', 'blocks'}, 'invalid memory encoding')
    result = {}
    def add(logical, mask):
        require(type(logical) is int and type(mask) is int and logical >= 0 and logical % BLOCK == 0
                and 0 < mask <= FULL and logical + mask.bit_length() * PAGE <= length,
                'invalid memory bitmap')
        require(not result.get(logical, 0) & mask, 'overlapping memory description')
        result[logical] = result.get(logical, 0) | mask
    for start, size in value['ranges']:
        require(type(start) is int and type(size) is int and start >= 0 and size > 0
                and (start | size) % PAGE == 0 and start + size <= length, 'invalid memory range')
        end = start + size
        while start < end:
            base = start // BLOCK * BLOCK
            count = min(end - start, BLOCK - (start - base)) // PAGE
            add(base, ((1 << count) - 1) << ((start - base) // PAGE))
            start += count * PAGE
    for logical, mask in value['blocks']:
        add(logical, mask)
    return result


class MemberIndex:
    def __init__(self, generation, length):
        self.generation, self.length = generation, length
        self.revision = 0
        self.members = {}
        self.last = self.last_added = None

    def apply(self, frame):
        require(frame['generation'] == self.generation, 'memory generation changed')
        if frame == self.last:
            return self.last_added
        require(frame['from_revision'] == self.revision, 'stale memory revision')
        added = decode(frame['added'], self.length)
        dirty = decode(frame['dirty'], self.length)
        count = 0
        for logical, mask in added.items():
            require(not self.members.get(logical, 0) & mask, 'memory member already present')
            count += mask.bit_count()
        require(frame['revision'] == self.revision + count, 'incomplete memory tail')
        for logical, mask in dirty.items():
            present = self.members.get(logical, 0) | added.get(logical, 0)
            require(mask & present == mask, 'dirty page outside memory members')
        for logical, mask in added.items():
            self.members[logical] = self.members.get(logical, 0) | mask
        self.revision = frame['revision']
        self.last, self.last_added = copy.deepcopy(frame), added
        return added

    def observe(self, rows, revision, *, frozen=False):
        current, dirty = {}, {}
        for logical, members, changed in rows:
            require(logical not in current and 0 < members <= FULL and changed & members == changed,
                    'invalid kernel memory block')
            current[logical] = members
            if frozen and changed:
                dirty[logical] = changed
        for logical, mask in self.members.items():
            require(current.get(logical, 0) & mask == mask, 'memory members disappeared')
        added = {logical: mask & ~self.members.get(logical, 0) for logical, mask in current.items()}
        frame = dict(generation=self.generation, from_revision=self.revision, revision=revision,
                     added=encode(added), dirty=encode(dirty))
        self.apply(frame)
        return frame

    def stage_frame(self, binding, added, revision):
        return dict(ranges=[[start, binding['offset'] + start, size, binding['index'],
                            binding['generation'], start] for start, size in ranges(added)],
                    pages=self.revision, revision=revision, layer=binding['layer'])
