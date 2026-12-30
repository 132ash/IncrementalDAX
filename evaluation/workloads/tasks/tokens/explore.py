"""Calibrate a literal-overlap filter on OpenThoughts SFT examples.

Index every 16-byte window of each generated explanation and solution. Use a
stable 1/8 calibration fold of the available reference answers. A matching
question is the positive pair, a different question in the same domain the
negative. These labels measure retrieval, not proof of model contamination.
"""
from evaluation.workloads.tasks.c4.reference import _command


_HASH = """
import sys
sys.path.insert(0, str(Path('lib').resolve()))
import numpy as np

def fingerprints(text, stride):
    n = (len(text) - 16) // stride + 1
    left = np.ndarray(n, '<u8', text, strides=(stride,))
    right = np.ndarray(n, '<u8', text, offset=8, strides=(stride,))
    return (left * np.uint64(0x9e3779b97f4a7c15)) ^ right
"""


def prepare(stage):
    return _command(f"stage = {stage}\n" + """
root = Path('/opt/offline-cache')
if not stage:
    import zipfile
    for lib in ('pyarrow', 'numpy'):
        wheel, = (root / 'wheels').glob(lib+'-*.whl')
        with zipfile.ZipFile(wheel) as z:
            z.extractall('lib')
""" + _HASH + r"""
import pyarrow.parquet as pq
from itertools import islice
columns = ['problem', 'domain', 'deepseek_reasoning', 'deepseek_solution', 'ground_truth_solution']
data = pq.ParquetFile(root / 'train-00000-of-00001.parquet')
assert data.metadata.num_rows == 1000
batches = data.iter_batches(batch_size=250, columns=columns, use_threads=False)
rows = next(islice(batches, stage, None)).to_pylist()
records, probes = [], []
prefix = f'sft-{stage}'
with open(prefix+'.idx', 'xb') as index, open(prefix+'.txt', 'xb') as out:
    for i, row in enumerate(rows):
        text = (row['deepseek_reasoning']+'\n'+row['deepseek_solution']).encode()
        records.append([out.tell(), len(text), index.tell()])
        out.write(text)
        keys = fingerprints(text, 1)
        order = keys.argsort()
        index.write(keys[order].tobytes())
        index.write(order.astype('<u4').tobytes())
        ref = row['ground_truth_solution']
        if not ref or len(ref.encode()) < 16 or sha256(row['problem'].encode()).digest()[0] >= 32:
            continue
        for step in range(1, len(rows)):
            j = (i + step) % len(rows)
            if rows[j]['domain'] == row['domain'] and rows[j]['problem'] != row['problem']:
                probes.append([i, j, ref])
                break
    assert probes and len(rows) == 250
    print(stage, len(probes), out.tell(), index.tell())
Path(prefix+'.json').write_text(json.dumps(dict(records=records, probes=probes)))
""")


_CASES = """
previous = Path(f'cutoff-{stage-1}.txt')
base = int(previous.read_text()) if previous.exists() else 17
step = 8 >> stage
cutoff = base + (step if choice else -step)

def examples():
    for j in range(stage + 1):
        prefix = f'sft-{j}'
        data = json.loads(Path(prefix+'.json').read_bytes())
        with open(prefix+'.txt', 'rb') as src:
            for pos, neg, ref in data['probes']:
                for i in (pos, neg):
                    offset, size, index = data['records'][i]
                    src.seek(offset)
                    text = src.read(size)
                    assert len(text) == size
                    yield j, i, int(i == pos), ref.encode(), text, index
"""


def solve(stage, i):
    return _command(f"stage, choice = {stage}, {i}\n" + _HASH + _CASES + """
results = []
for j, i, label, ref, text, offset in examples():
    count = len(text) - 15
    with open(f'sft-{j}.idx', 'rb') as index:
        index.seek(offset)
        keys = np.frombuffer(index.read(8*count), '<u8')
        starts = np.frombuffer(index.read(4*count), '<u4')
    assert len(keys) == len(starts) == count
    query = fingerprints(ref, 16)
    loc = keys.searchsorted(query)
    hits = 0
    for k in np.flatnonzero(keys[loc.clip(max=count-1)] == query):
        at = int(loc[k])
        chunk = ref[k*16:k*16+16]
        while at < count and keys[at] == query[k]:
            p = int(starts[at])
            if text[p:p+16] == chunk:
                hits += 1
                break
            at += 1
    matched = int(1000*hits >= cutoff*len(query))
    results.append([j, i, label, hits, len(query), matched])
Path('retrieval.json').write_text(json.dumps(dict(cutoff=cutoff, results=results)))
print(cutoff, len(results), sum(row[-1] for row in results))
""")


def score(stage, i):
    return _command(f"stage = {stage}\n" + """
plan = json.loads(Path('retrieval.json').read_bytes())
Path(f'cutoff-{stage}.txt').write_text(str(plan['cutoff']))
print(sum(label == decision for _, _, label, _, _, decision in plan['results']))
""")


def verify(stage, i):
    return _command(f"stage, choice = {stage}, {i}\n" + _CASES + """
plan = json.loads(Path('retrieval.json').read_bytes())
assert plan['cutoff'] == cutoff
results = iter(plan['results'])
for j, i, label, ref, text, offset in examples():
    total = len(ref)//16
    hits = sum(ref[p:p+16] in text for p in range(0, 16*total, 16))
    assert next(results) == [j, i, label, hits, total, int(1000*hits >= cutoff*total)]
assert next(results, None) is None
print(cutoff, len(plan['results']))
""")


def artifact():
    return _command("print(sha256(Path('retrieval.json').read_bytes()).hexdigest())")
