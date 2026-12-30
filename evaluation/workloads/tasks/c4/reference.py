"""Offline C4 resharding experiment. The two cuts are ingestion and layout planning.

Use the record rotation from the original reshard-c4-data verifier (4285065a^).
For both the raw and rotated slice, hash sorted filename, NUL, binary file SHA-256.
Each virtual shard is one byte range of corpus.bin. Its digest lets downstream
workers validate the response to a range request without storing a second copy.
"""
import shlex


def _command(source):
    return "python3 -I -c " + shlex.quote(
        "import json\nfrom hashlib import sha256\nfrom pathlib import Path\n" + source
    )


def setup():
    return _command(r"""
paths = sorted(Path('c4_sample').iterdir())
assert len(paths) == 9898
with paths[-1].open('rb') as f:
    previous = f.readline()
original, rows = sha256(), []
with open('corpus.bin', 'xb') as out:
    for path in paths:
        assert path.is_file() and not path.is_symlink()
        data = path.read_bytes()
        original.update(path.name.encode() + b'\0' + sha256(data).digest())
        head, newline, tail = data.partition(b'\n')
        rotated = previous + tail
        previous = head + newline
        out.write(rotated)
        rows.append([path.name, len(rotated), sha256(rotated).hexdigest()])
    assert out.tell() == 817461269
assert original.hexdigest() == '24832e9d1785a59044b5395d3d8f439ef50456f1ca6fefd9e67029dacef09ed7'
Path('records.json').write_text(json.dumps(rows))
print(len(rows), Path('corpus.bin').stat().st_size)
""")


# Each shard holds complete files so a lookup never crosses shard boundaries.
_PLAN = """
rows = json.loads(Path('records.json').read_text())
def boundaries(mib):
    cuts, used = [], 0
    for i, (_, size, _) in enumerate(rows):
        if used + size > mib * 2**20:
            cuts.append(i)
            used = 0
        used += size
    return cuts + [len(rows)]
"""


def refine():
    return _command(_PLAN + """
plans = [boundaries(mib) for mib in (8, 10, 12, 15)]
Path('plans.json').write_text(json.dumps(plans))
print([len(p) for p in plans])
""")


def solve(index):
    mib = (8, 10, 12, 15)[index]
    return _command(_PLAN + f"""
import mmap
limit = {mib} * 2**20
plan = Path('plans.json')
ends = json.loads(plan.read_text())[{index}] if plan.exists() else boundaries({mib})
""" + """
root = Path('shards')
root.mkdir()
first, offset, parts = 0, 0, []
with open('corpus.bin', 'rb') as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as corpus:
    with memoryview(corpus) as data:
        for end in ends:
            entries = rows[first:end]
            size = sum(row[1] for row in entries)
            assert 0 < size <= limit
            digest = sha256(data[offset:offset + size]).hexdigest()
            parts.append([offset, size, digest, entries])
            offset += size
            first = end
        assert first == len(rows) and offset == len(data)
(root / 'catalog.json').write_text(json.dumps([limit, parts]))
print(len(parts), offset)
""")


_CATALOG = """
root = Path('shards')
def catalog():
    return json.loads((root / 'catalog.json').read_text())
"""


def score():
    # Rank compact layouts only after checking both boundaries of every shard.
    return _command(_CATALOG + """
try:
    limit, parts = catalog()
    assert limit in [m * 2**20 for m in (8, 10, 12, 15)]
    cursor, count = 0, 0
    with open('corpus.bin', 'rb') as f:
        for offset, size, digest, entries in parts:
            assert cursor == offset and 0 < size <= limit and len(digest) == 64
            assert sum(r[1] for r in entries) == size
            cursor += size
            count += len(entries)
            for pos, (_, n, expected) in [(offset, entries[0]), (cursor - entries[-1][1], entries[-1])]:
                f.seek(pos)
                assert sha256(f.read(n)).hexdigest() == expected
        assert count == 9898 and cursor == f.seek(0, 2)
except (AssertionError, FileNotFoundError, IndexError, ValueError, TypeError, KeyError):
    print(0)
else:
    print(256 - len(parts))
""")


def finish(index):
    # Absolute offsets support direct point requests and largest-first dispatch.
    mode = ('name', 'largest')[index]
    return _command(_CATALOG + f"mode = {mode!r}\n" + """
lookup = []
for i, (offset, _, _, entries) in enumerate(catalog()[1]):
    for name, size, _ in entries:
        lookup.append([name, i, offset, size])
        offset += size
if mode == 'largest':
    lookup.sort(key=lambda r: (-r[3], r[0]))
else:
    lookup.sort()
(root / 'lookup.json').write_text(json.dumps([mode, lookup]))
print(mode, len(lookup))
""")


def artifact():
    return _command("""
root = Path('shards')
digest = sha256((root / 'catalog.json').read_bytes())
if (root / 'lookup.json').exists():
    digest.update((root / 'lookup.json').read_bytes())
print(digest.hexdigest())
""")


def verify():
    # Independently stream the ranges, reconstruct each file, and check greedy cuts.
    return _command(_CATALOG + r"""
expected = {root / 'catalog.json'}
restored, offsets = sha256(), []
limit, parts = catalog()
assert limit in [m * 2**20 for m in (8, 10, 12, 15)]
with open('corpus.bin', 'rb') as f:
    for i, (offset, length, fingerprint, entries) in enumerate(parts):
        assert offset == f.tell() and 0 < length <= limit and entries
        if i:
            assert parts[i - 1][1] + entries[0][1] > limit
        shard = sha256()
        for name, size, checksum in entries:
            offsets.append([name, i, f.tell(), size])
            assert 0 < size <= length
            data = f.read(size)
            assert len(data) == size
            shard.update(data)
            digest = sha256(data)
            assert digest.hexdigest() == checksum
            restored.update(name.encode() + b'\0' + digest.digest())
        assert f.tell() == offset + length and shard.hexdigest() == fingerprint
    assert not f.read(1)
assert len(offsets) == 9898
assert restored.hexdigest() == 'bfa54d6eecd7a3d2a4840eddffb58eedd979627f5c6e88b8a5c8b7cb306a9d7c'
lookup = root / 'lookup.json'
if lookup.exists():
    expected.add(lookup)
    mode, rows = json.loads(lookup.read_text())
    assert mode in ('name', 'largest')
    key = (lambda r: r[0]) if mode == 'name' else (lambda r: (-r[3], r[0]))
    assert rows == sorted(offsets, key=key)
assert expected == set(root.rglob('*'))
assert not root.is_symlink()
for path in expected:
    assert path.is_file() and not path.is_symlink() and path.stat().st_size <= 15 * 2**20
print(len(offsets), restored.hexdigest())
""")
