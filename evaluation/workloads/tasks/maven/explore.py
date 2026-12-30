"""Publish an offline JVM build mirror and choose transfer pack sizes.

The pinned Log4j2 image contains a JDK and its populated Maven repository.
Publish regular files, indexed by path and mode. Keep large members individually
addressable. Pack small members into contiguous transfer ranges per release.
"""
from evaluation.workloads.tasks.c4.reference import _command


def prepare(stage):
    return _command(f"stage = {stage}\n" + r"""
import tarfile
source = Path('/opt/offline-cache') / ('m2-repo.tar' if stage else 'java-17.0.14-zulu.tar')
prefix = f'mirror-{stage}'
rows = []
with tarfile.open(source, 'r:') as tar, open(prefix+'.small', 'xb') as small, open(prefix+'.large', 'xb') as large:
    for member in tar:
        if not member.isfile():
            continue
        if stage:
            name = member.name
            group = 1 if name.startswith('repository/com/') else 2 if name.startswith('repository/org/apache/') else 3
            if group != stage:
                continue
        hot = member.size <= 256 * 1024
        out = small if hot else large
        offset = out.tell()
        h = sha256()
        with tar.extractfile(member) as src:
            while block := src.read(1 << 20):
                out.write(block)
                h.update(block)
        assert out.tell() == offset + member.size
        rows.append([member.name, member.mode, hot, offset, member.size, h.hexdigest()])
    print(stage, len(rows), small.tell(), large.tell())
    assert small.tell() and large.tell()
previous = Path('packs.json')
# Refine the winning request size if this branch descends from a scored plan.
center = json.loads(previous.read_text())['limit'] if previous.exists() else 1024
data = json.dumps(dict(center=center, members=rows)).encode()
Path(prefix+'.json').write_bytes(data)
print(sha256(data).hexdigest())
""")


_CONFIG = """
def catalog(j):
    return json.loads(Path(f'mirror-{j}.json').read_bytes())
center = catalog(stage)['center']
step = 512 >> stage
limit = max(256, center - step) if choice == 0 else center + step
"""


def solve(stage, i):
    return _command(f"stage, choice = {stage}, {i}\n" + _CONFIG + """
packs = []
for j in range(stage+1):
    with open(f'mirror-{j}.small', 'rb') as f:
        start = end = 0
        for _, _, hot, offset, size, _ in catalog(j)['members']:
            if not hot:
                continue
            assert offset == end
            if end + size - start > limit * 1024:
                packs.append([j, start, end-start, sha256(f.read(end-start)).hexdigest()])
                start = end
            end += size
        packs.append([j, start, end-start, sha256(f.read()).hexdigest()])
        assert end == f.tell()
Path('packs.json').write_text(json.dumps(dict(limit=limit, packs=packs)))
print(limit, len(packs), sum(p[2] for p in packs))
""")


def score(stage, i):
    # Equal weight for one extra request and 1 MiB of worst-case retransmission.
    return _command("""
packs = json.loads(Path('packs.json').read_text())['packs']
print(1000000000 - len(packs) * (1 << 20) - max(p[2] for p in packs))
""")


def artifact():
    return _command("print(sha256(Path('packs.json').read_bytes()).hexdigest())")


def verify(stage, i):
    return _command(f"stage, choice = {stage}, {i}\n" + _CONFIG + """
plan = json.loads(Path('packs.json').read_text())
assert plan['limit'] == limit
packs = iter(plan['packs'])
count = 0
for j in range(stage+1):
    large = end = 0
    with open(f'mirror-{j}.small', 'rb') as f:
        for name, mode, hot, off, size, digest in catalog(j)['members']:
            assert hot == (size <= 256 * 1024)
            if not hot:
                assert off == large
                large += size
                continue
            assert off == f.tell()
            if not size:
                assert digest == sha256(b'').hexdigest()
                continue
            if off == end:
                group, start, length, expected = next(packs)
                assert group == j and start == off and 0 < length <= limit*1024
                if off:
                    assert prior + size > limit*1024
                prior, end, h = length, off+length, sha256()
            data = f.read(size)
            assert len(data) == size and sha256(data).hexdigest() == digest and f.tell() <= end
            h.update(data)
            if f.tell() == end:
                assert h.hexdigest() == expected
            count += 1
        assert f.tell() == end and not f.read(1)
    assert Path(f'mirror-{j}.large').stat().st_size == large
assert next(packs, None) is None
print(stage, count)
""")
