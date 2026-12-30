"""Controlled CPU sentiment serving on the offline DistilBERT SST-2 image.

Export a PyTorch deployment checkpoint, then tune the input length on a small
fixed calibration set. Only verification supplies the held-out requests.
"""
import shlex


_COMMON = """import json
from pathlib import Path
"""

_TORCH = """import torch
from transformers import AutoConfig, AutoModelForSequenceClassification, AutoTokenizer
source = '/opt/asb-input'
torch.set_num_threads(1)
torch.manual_seed(0)
"""

_CALIBRATION = """
reviews = [
    'I loved every minute of this film.',
    'This was a terrible movie.',
    'The opening was awful but the rest was brilliant and I loved it.',
    'A charming start cannot save this horribly boring movie.',
    'I watched it last night with my family and everyone absolutely loved it.',
    'I watched it yesterday with a friend and we both hated it.',
    'At first I was worried about the cast and the story, but by the end I was delighted. Highly recommended!',
    'The best part was walking out of this dreadful film.',
]
lengths = [6, 10, 16, 32]
def tokenize(texts, length):
    tokenizer = AutoTokenizer.from_pretrained(source, local_files_only=True)
    return dict(tokenizer(texts, padding=True, truncation=True, max_length=length))
"""

_PREDICT = """
cfg = AutoConfig.from_pretrained(source, local_files_only=True)
with torch.device('meta'):
    model = AutoModelForSequenceClassification.from_config(cfg)
state = torch.load('classifier.pt', mmap=True, map_location='cpu', weights_only=True)
model.load_state_dict(state, strict=True, assign=True)
# DistilBERT omits this non-persistent buffer from the saved state.
model.distilbert.embeddings.position_ids = torch.arange(cfg.max_position_embeddings).unsqueeze(0)
assert all(p.device.type == 'cpu' for p in (*model.parameters(), *model.buffers()))
model.eval()
def predict(batch):
    with torch.inference_mode():
        return model(**{k: torch.tensor(v) for k, v in batch.items()}).logits.argmax(-1).tolist()
"""


def _command(source):
    return "python3 -I -c " + shlex.quote(_COMMON + source)


def setup():
    return _command(_TORCH + """
model = AutoModelForSequenceClassification.from_pretrained(source, local_files_only=True, use_safetensors=True)
assert model.config.id2label == {0: 'NEGATIVE', 1: 'POSITIVE'}
with open('classifier.pt', 'xb') as out:
    torch.save(model.eval().state_dict(), out)
print('parameters', sum(p.numel() for p in model.parameters()))
""")


def refine():
    return _command(_TORCH + _CALIBRATION + """
batches = [tokenize(reviews, n) for n in lengths]
Path('calibration.json').write_text(json.dumps(batches))
print([len(b['input_ids'][0]) for b in batches])
""")


def solve(index):
    return _command(_TORCH + _CALIBRATION + _PREDICT + f"index = {index}\n" + """
length = lengths[index]
cache = Path('calibration.json')
batch = json.loads(cache.read_text())[index] if cache.exists() else tokenize(reviews, length)
labels = predict(batch)
Path('predictions.json').write_text(json.dumps([length, labels]))
print(length, labels)
""")


def score():
    return _command("""
_, labels = json.loads(Path('predictions.json').read_text())
expected = [1, 0, 1, 0, 1, 0, 1, 0]
print(sum(a == b for a, b in zip(labels, expected)) if len(labels) == len(expected) else 0)
""")


def finish(index):
    report = (
        "report = dict(negative=labels.count(0), positive=labels.count(1))",
        "report = dict(flagged=[i for i, label in enumerate(labels) if label == 0])",
    )[index]
    return _command("""
_, labels = json.loads(Path('predictions.json').read_text())
""" + report + """
Path('report.json').write_text(json.dumps(report))
print(report)
""")


def artifact():
    return _command("""
from hashlib import sha256
digest = sha256(Path('predictions.json').read_bytes())
report = Path('report.json')
if report.exists():
    digest.update(report.read_bytes())
print(digest.hexdigest())
""")


def verify():
    return _command(_TORCH + _CALIBRATION + _PREDICT + """
length, labels = json.loads(Path('predictions.json').read_text())
assert length in lengths
assert labels == predict(tokenize(reviews, length))
report = Path('report.json')
if report.exists():
    assert json.loads(report.read_text()) in [
        dict(negative=8-sum(labels), positive=sum(labels)),
        dict(flagged=[i for i in range(8) if not labels[i]]),
    ]
test = [
    'This is a fantastic movie, a real delight.',
    'What a waste of time. The acting was awful.',
    'After a long day at work I chose this movie and it was absolutely wonderful.',
    'After a long day at work I chose this movie and it was absolutely dreadful.',
]
predictions = predict(tokenize(test, length))
print(predictions)
raise SystemExit(0 if predictions == [1, 0, 1, 0] else 1)
""")
