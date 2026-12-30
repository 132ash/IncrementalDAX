"""Package the offline DistilBERT weights and calibrate symmetric INT8 scales.

Export four CPU deployment shards. Tune the positional embedding and query
projections, keeping the remaining weights available in FP32 for serving.
The score measures weight reconstruction error, not prediction accuracy.
"""
from evaluation.workloads.tasks.c4.reference import _command


def prepare(stage):
    return _command(f"stage = {stage}\n" + """
import numpy as np
with open('/opt/asb-input/model.safetensors', 'rb') as src, open(f'weights-{stage}.bin', 'xb') as dst:
    header = src.read(int.from_bytes(src.read(8), 'little'))
    assert sha256(header).hexdigest() == 'd72907ffe9cbae76171cd9cdb6716c89efea30c92398f40c4b7ab38fa80d2e4a'
    base = src.tell()
    entries = {}
    for name, info in json.loads(header).items():
        if name == '__metadata__':
            continue
        if name.startswith('distilbert.embeddings.'):
            group = 0
        elif name.startswith('distilbert.transformer.layer.'):
            group = 1 + int(name.split('.')[3]) // 2
        else:
            assert name.startswith(('classifier.', 'pre_classifier.'))
            group = 3
        if group != stage:
            continue
        assert info['dtype'] == 'F32'
        start, stop = info['data_offsets']
        src.seek(base + start)
        values = np.frombuffer(src.read(stop - start), dtype='<f4').reshape(info['shape'])
        # CPU inference with row vectors consumes linear weights as [in, out].
        if values.ndim == 2 and group != 0:
            values = values.T
        data = values.tobytes()
        entries[name] = [dst.tell(), values.shape, sha256(data).hexdigest()]
        dst.write(data)
    assert len(entries) == [4, 32, 32, 36][stage]
    encoded = json.dumps(entries, sort_keys=True).encode()
    Path(f'weights-{stage}.json').write_bytes(encoded)
    print(stage, len(entries), dst.tell(), sha256(encoded).hexdigest())
""")


def _policy(stage, i):
    return f"stage, candidate = {stage}, {i}\n" + """
previous = Path(f'clip-{stage-1}.txt')
if previous.exists():
    clip = min(10000, int(previous.read_text()) + (-100, 100)[candidate])
else:
    clip = (9600, 10000)[candidate]
"""


_LOAD = """
import numpy as np
def projections():
    for n in range(stage + 1):
        entries = json.loads(Path(f'weights-{n}.json').read_bytes())
        with open(f'weights-{n}.bin', 'rb') as f:
            for name, (offset, shape, digest) in entries.items():
                if name.endswith(('position_embeddings.weight', 'attention.q_lin.weight')):
                    f.seek(offset)
                    data = f.read(shape[0] * shape[1] * 4)
                    assert sha256(data).hexdigest() == digest
                    yield name, np.frombuffer(data, dtype='<f4').reshape(shape)
"""


def solve(stage, i):
    return _command(_policy(stage, i) + _LOAD + """
report = {}
with open('scales.bin', 'wb') as out:
    for name, x in projections():
        peak = np.maximum(np.abs(x).max(axis=1, keepdims=True), np.float32(1e-15))
        scale = peak * np.float32(clip / (10000 * 127))
        q = np.rint(x / scale).clip(-127, 127).astype('i1')
        error = np.abs(x - q * scale).sum(dtype=np.float64)
        report[name] = [out.tell(), x.size, round(float(error) * 1e6), sha256(q.tobytes()).hexdigest()]
        out.write(scale.tobytes())
assert len(report) == 1 + 2 * stage
Path('calibration.json').write_text(json.dumps([clip, report], sort_keys=True))
print(clip, len(report), sum(row[1] for row in report.values()))
""")


def score(stage, i):
    return _command(_policy(stage, i) + """
value, report = json.loads(Path('calibration.json').read_text())
assert value == clip
error = sum(row[2] for row in report.values()) * 1000 // sum(row[1] for row in report.values())
Path(f'clip-{stage}.txt').write_text(str(clip))
print(1000000000 - error)
""")


def artifact():
    return _command("""
digest = sha256(Path('calibration.json').read_bytes())
digest.update(Path('scales.bin').read_bytes())
print(digest.hexdigest())
""")


def verify(stage, i):
    return _command(_policy(stage, i) + _LOAD + """
value, report = json.loads(Path('calibration.json').read_text())
assert clip == value and len(report) == 1 + 2 * stage
with open('scales.bin', 'rb') as f:
    for name, x in projections():
        offset, count, expected, digest = report.pop(name)
        assert f.tell() == offset and x.size == count
        scales = np.frombuffer(f.read(4 * len(x)), dtype='<f4')
        maximum = np.maximum(np.maximum(x.max(axis=1), -x.min(axis=1)), np.float32(1e-15))
        assert np.array_equal(scales, maximum * np.float32(clip / 1270000))
        q = np.round(np.clip(x / scales[:, None], -127, 127)).astype('i1')
        assert sha256(q.tobytes()).hexdigest() == digest
        delta = np.abs(q * scales[:, None] - x).sum(dtype=np.float64)
        assert round(float(delta) * 1e6) == expected
    assert not f.read(1) and not report
print(clip, 1 + 2 * stage)
""")
