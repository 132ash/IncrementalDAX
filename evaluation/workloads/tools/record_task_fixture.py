"""Record fixed HF or C4 replies in real upstream VMs. No model or provider credentials."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

from common import REPO, ROOT, read_json
from live_sample_rollouts import metadata
from record_offline_smoke import FixedReplies
from sampling import Sampler, budgets
from task_inputs import PUBLIC, admit
from evaluation.rollout.backends import a_options, add_a_arguments, backend_options, UPSTREAM
from evaluation.rollout.matrix import target_identity
from evaluation.rollout.runtime import resolve_target

HF = "hf-model-inference"
C4 = "reshard-c4-data"
STRATEGY = {HF: "setup-prefix", C4: "cold-grpo"}

# The existing setup probe requires the copied model to be unmapped at capture.
HF_SETUP = """mkdir -p /app/model_cache/sentiment_model &&
cp /opt/asb-input/* /app/model_cache/sentiment_model/"""

HF_SERVICE = """cat >/app/server.py <<'SERVER'
from pathlib import Path
from flask import Flask, request, jsonify
from transformers import pipeline

path = '/app/model_cache/sentiment_model'
infer = pipeline('sentiment-analysis', model=path, tokenizer=path, device=-1)
weights = path + '/model.safetensors'
mapped = weights in Path('/proc/self/maps').read_text()
if not mapped:
    # Some loaders copy the tensors and drop the file mapping. In that case
    # record an explicit integrity read, not a claim of mapped storage.
    import hashlib
    with open(weights, 'rb') as f:
        if hashlib.file_digest(f, 'sha256').hexdigest() != '7c3919835e442510166d267fe7cbe847e0c51cd26d9ba07b89a57b952b49b8aa':
            raise ValueError('unexpected model')
app = Flask(__name__)

@app.post('/sentiment')
def service():
    text = (request.get_json(silent=True) or {}).get('text')
    if not isinstance(text, str):
        return jsonify(error='expected text'), 400
    pred = infer(text)[0]
    label = pred['label'].lower()
    scores = {k: pred['score'] if k == label else 1-pred['score'] for k in ('negative', 'positive')}
    return jsonify(sentiment=label, confidence=scores)

app.run(host='0.0.0.0', port=5000)
SERVER
python3 /app/server.py </dev/null >/tmp/service.log 2>&1 &
service_pid=$!
python3 - "$service_pid" <<'PROBE'
import json, socket, sys, time, urllib.request
from pathlib import Path
for _ in range(120):
    try:
        with socket.create_connection(('127.0.0.1', 5000), timeout=1):
            break
    except OSError:
        time.sleep(1)
else:
    raise RuntimeError('service unavailable')
req = urllib.request.Request('http://127.0.0.1:5000/sentiment', b'{"text":"SENTENCE"}',
                             {'Content-Type': 'application/json'})
with urllib.request.urlopen(req, timeout=30) as response:
    label = json.load(response)['sentiment']
if label != 'EXPECTED':
    raise ValueError(label)
maps = Path('/proc', sys.argv[1], 'maps').read_text()
print(label, 'mapped' if '/app/model_cache/sentiment_model/model.safetensors' in maps else 'loaded')
PROBE"""

C4_SCRIPTS = """cat >pyproject.toml <<'PROJECT'
[project]
name="roundtrip"
version="0.0.1"
requires-python=">=3.10"
dependencies=[]
PROJECT
cat >compress.py <<'COMPRESS'
from pathlib import Path
import subprocess, sys
src, out = map(Path, sys.argv[1:])
out.mkdir(exist_ok=True)
with subprocess.Popen(['tar', '-C', src, '-cf', '-', '.'], stdout=subprocess.PIPE) as tar:
    i = 0
    while buf := tar.stdout.read(14 * 1024**2):
        folder = out / str(i // 25)
        folder.mkdir(exist_ok=True)
        (folder / f'{i:06d}').write_bytes(buf)
        i += 1
    if tar.wait():
        raise RuntimeError('archive failed')
COMPRESS
cat >decompress.py <<'DECOMPRESS'
from pathlib import Path
import subprocess, sys
out = Path(sys.argv[1])
parts = sorted(out.glob('*/*'), key=lambda path: path.name)
with subprocess.Popen(['tar', '-C', out, '-xf', '-'], stdin=subprocess.PIPE) as tar:
    for part in parts:
        tar.stdin.write(part.read_bytes())
        part.unlink()
    tar.stdin.close()
    if tar.wait():
        raise RuntimeError('extraction failed')
for folder in {part.parent for part in parts}:
    folder.rmdir()
DECOMPRESS
uv sync --offline >/tmp/fixture-sync.log 2>&1"""

# Task writes happen in TOOL events. The unchanged verifier performs a separate
# round trip in its own temporary directory in VERIFY.
C4_PACK = "uv run --offline --no-sync python compress.py c4_sample fixture-shards"
C4_UNPACK = """uv run --offline --no-sync python decompress.py fixture-shards &&
uv run --offline --no-sync python - <<'CHECK'
from pathlib import Path
import filecmp
src, out = Path('c4_sample'), Path('fixture-shards')
files = [p.relative_to(src) for p in src.rglob('*') if p.is_file()]
if len(files) != 9898 or any(not filecmp.cmp(src/p, out/p, shallow=False) for p in files):
    raise ValueError('C4 round trip differs')
print('restored', len(files))
CHECK"""


class TaskReplies(FixedReplies):
    def __init__(self, task):
        self.commands, self.replies = {}, {}

        def turn(branch, number, command=None):
            key = f"g0-r{branch}-{number}"
            if command:
                self.commands[key] = command
            self.replies[key] = dict(call_ids=[key] if command else [], observed_wait_ns=0,
                                     finish_reason="tool_calls" if command else "stop")

        if task == HF:
            turn(1, 1, HF_SETUP)
            for branch, text, label in ((2, "I loved this excellent movie.", "positive"),
                                        (3, "I hate this awful movie.", "negative")):
                turn(branch, 2, HF_SERVICE.replace("SENTENCE", text).replace("EXPECTED", label))
                turn(branch, 3)
        elif task == C4:
            for branch in (1, 2):
                for number, command in enumerate((C4_SCRIPTS, C4_PACK, C4_UNPACK, None), 1):
                    turn(branch, number, command)
        else:
            raise ValueError(task)


class FixtureSampler(Sampler):
    async def run(self, workload, plan=None):
        result = await super().run(workload, plan)
        # A passing verifier alone does not prove the earlier task commands ran.
        failures = [e["event_id"] for e in self.trace.events if e["kind"] == "TOOL"
                    and e["payload"]["expected"]["exit_code"] != 0]
        result.update(source="fixture", failed_tools=failures)
        if (failures or self.api.replies or result["samples"] != 2
                or result["successes"] != 2 or result["requests"] != 0):
            result["status"] = "FAIL"
        return result


async def record(args):
    sys.path.insert(0, str(REPO / "evaluation/AgentSandboxBench/scripts"))
    from evaluation_runtime import run_case

    strategy = STRATEGY[args.task]
    contract = admit(ROOT / "tasks" / args.task, strategy, args.asset_cache)
    replies = TaskReplies(args.task)
    options = backend_options(read_json(args.target), UPSTREAM, args)
    options["drop_host_caches"] = False
    target = resolve_target(UPSTREAM, options)
    limits = budgets(strategy, dict(group_size=2, max_live_vms=2, max_snapshots=int(args.task == HF),
                                    max_tools=4, max_turns=4, step_timeout_sec=900))
    meta = metadata("fixture-" + args.task, strategy, limits, replies.cfg, contract, target["build_id"])
    meta.update(source="fixture", sampling_config_id=target_identity(UPSTREAM, target, meta))
    meta.update(sampling_a_settings=a_options(target), sampling_cold=target["drop_host_caches"])
    case = dict(**a_options(target), backend=UPSTREAM, build_id=target["build_id"], config_id=meta["sampling_config_id"],
                host_id=meta["host_id"], workload=args.task, monitor_profile="light", source="fixture")
    workload = dict(spec=dict(task_id=args.task, image=meta["image"], branch_type=strategy, **meta["resources"]),
                    uploads=contract["uploads"], bootstrap=meta["bootstrap"], env=meta["env"],
                    cwd=meta["cwd"], input_digest=meta["task_version"])
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)

    def engine(backend, policy):
        return FixtureSampler(backend, meta, contract, replies, args.output)

    result = await run_case(case, workload, dict(mode="diagnostic"), target, args.output / "measurement",
                            engine_factory=engine)
    fields = ("status", "samples", "successes", "campaign", "requests", "failed_tools", "error")
    print(json.dumps(dict(source="fixture", **{k: result.get(k) for k in fields})))
    return int(result["status"] != "PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", choices=STRATEGY, required=True)
    parser.add_argument("--asset-cache", type=Path, default=PUBLIC)
    add_a_arguments(parser)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    sys.exit(asyncio.run(record(parser.parse_args())))
