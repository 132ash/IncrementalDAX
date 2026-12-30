"""C4 BPO pilot. Publish four immutable training/validation blocks.

Keep the original first-line rotation across block boundaries. The split is
stable across releases. Each child delivers a size-bounded validation catalog
for its release. Both packing and verification use the actual selected bytes.
"""
from evaluation.workloads.tasks.c4.reference import _command

RELEASES = 4
LIMITS = (8, 15)


def publish(i):
    return _command(f"i = {i}\nreleases = {RELEASES}\n" + r"""
paths = sorted(Path('c4_sample').iterdir())
assert len(paths) == 9898
start, stop = [len(paths) * n // releases for n in (i, i + 1)]
with paths[start - 1].open('rb') as f:
    previous = f.readline()
rows = []
with open(f'train-{i}.bin', 'xb') as train, open(f'valid-{i}.bin', 'xb') as valid:
    for path in paths[start:stop]:
        assert path.is_file() and not path.is_symlink()
        data = path.read_bytes()
        head, newline, tail = data.partition(b'\n')
        rotated, previous = previous + tail, head + newline
        selected = int(sha256(path.name.encode()).hexdigest(), 16) % 10 == 0
        out = valid if selected else train
        rows.append([path.name, sha256(data).hexdigest(), selected, out.tell(),
                     len(rotated), sha256(rotated).hexdigest()])
        out.write(rotated)
    sizes = [train.tell(), valid.tell()]
    assert min(sizes) > 0
encoded = json.dumps(rows).encode()
Path(f'block-{i}.json').write_bytes(encoded)
if i + 1 == releases:
    raw, restored, total = sha256(), sha256(), 0
    for j in range(releases):
        for name, original, _, _, n, rotated in json.loads(Path(f'block-{j}.json').read_bytes()):
            raw.update(name.encode() + b'\0' + bytes.fromhex(original))
            restored.update(name.encode() + b'\0' + bytes.fromhex(rotated))
            total += n
    assert total == 817461269
    assert raw.hexdigest() == '24832e9d1785a59044b5395d3d8f439ef50456f1ca6fefd9e67029dacef09ed7'
    assert restored.hexdigest() == 'bfa54d6eecd7a3d2a4840eddffb58eedd979627f5c6e88b8a5c8b7cb306a9d7c'
print(i, len(rows), *sizes, sha256(encoded).hexdigest())
""")


def solve(i, limit):
    return _command(f"release, limit = {i}, {limit} * 2**20\n" + """
parts = []
for j in range(release + 1):
    rows = json.loads(Path(f'block-{j}.json').read_bytes())
    with open(f'valid-{j}.bin', 'rb') as f:
        start = 0
        for _, _, valid, pos, n, _ in rows:
            if not valid:
                continue
            assert n <= limit
            if pos + n - start > limit:
                parts.append([j, start, pos - start, sha256(f.read(pos - start)).hexdigest()])
                start = pos
        last = f.read()
        assert 0 < len(last) <= limit
        parts.append([j, start, len(last), sha256(last).hexdigest()])
Path('delivery.json').write_text(json.dumps(parts))
print(len(parts), sum(p[2] for p in parts))
""")


def artifact():
    return _command("print(sha256(Path('delivery.json').read_bytes()).hexdigest())")


def verify(i, limit):
    return _command(f"release, limit = {i}, {limit} * 2**20\n" + """
parts = iter(json.loads(Path('delivery.json').read_bytes()))
count = total = 0
for j in range(release + 1):
    rows = json.loads(Path(f'block-{j}.json').read_bytes())
    end = 0
    assert sum(r[4] for r in rows if not r[2]) == Path(f'train-{j}.bin').stat().st_size
    with open(f'valid-{j}.bin', 'rb') as f:
        for name, _, valid, pos, n, expected in rows:
            assert valid == (int(sha256(name.encode()).hexdigest(), 16) % 10 == 0)
            if not valid:
                continue
            assert f.tell() == pos
            if pos == end:
                k, off, size, digest = next(parts)
                assert k == j and off == pos and 0 < size <= limit
                if pos:
                    assert prior + n > limit
                end, prior, block = pos + size, size, sha256()
            data = f.read(n)
            assert len(data) == n and sha256(data).hexdigest() == expected
            block.update(data)
            assert f.tell() <= end
            if f.tell() == end:
                assert block.hexdigest() == digest
            total += n
            count += 1
        assert f.tell() == end and not f.read(1)
assert next(parts, None) is None
print(count, total)
""")


def waves():
    """Use one topology definition for collection and validation."""
    names = [f'cut{i}' for i in range(RELEASES)]
    for i, name in enumerate(names):
        yield [(name, names[i - 1] if i else None, name, [('TOOL', publish(i))])], []
    yield [
        (f'r{i}m{limit}', name, None, [('TOOL', solve(i, limit)), ('ARTIFACT', artifact()),
                                      ('VERIFY', verify(i, limit))])
        for i, name in enumerate(names) for limit in LIMITS
    ], names
