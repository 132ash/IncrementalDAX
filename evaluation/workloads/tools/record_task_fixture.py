"""Run a Bash JSONL trace or a built-in task check on AgentENV without a model."""
import argparse
import asyncio
import json
from pathlib import Path
import shlex
import sys

from common import ROOT, inside, read_json, sha256
from live_sample_rollouts import metadata
from record_offline_smoke import FixedReplies
from sampling import Sampler, budgets
from task_inputs import PUBLIC, admit
from evaluation.rollout.backends import a_options, add_a_arguments, backend_options, UPSTREAM
from evaluation.rollout.matrix import target_identity
from evaluation.rollout.runtime import load_asb_runtime, resolve_target

HF = "hf-model-inference"
C4 = "reshard-c4-data"
XARRAY = "pydata__xarray-6992"
STRATEGY = {HF: "setup-prefix", C4: "cold-grpo", XARRAY: "branch-uniform"}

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
C4_CHECK = """uv run --offline --no-sync python - <<'CHECK'
from pathlib import Path
import filecmp

def tree(root):
    entries = {}
    for p in root.rglob('*'):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            raise ValueError('unexpected C4 entry')
        entries[p.relative_to(root)] = p.is_file()
    return entries

src, out = Path('c4_sample'), Path('fixture-shards')
original = tree(src)
files = [p for p in original if original[p]]
if (len(files) != 9898 or tree(out) != original or
        any(not filecmp.cmp(src/p, out/p, shallow=False) for p in files)):
    raise ValueError('C4 round trip differs')
print('restored', len(files))
CHECK"""
C4_UNPACK = "uv run --offline --no-sync python decompress.py fixture-shards &&\n" + C4_CHECK

# The parent consumes the shards in place. A child restored from the previous
# turn must still have the same Bash and all the original shard files.
C4_SHARDS = """python3 - MODE <<'SHARDS'
from pathlib import Path
import hashlib, json, sys
root = Path('fixture-shards')
parts = {}
for path in [root, *root.rglob('*')]:
    if path.is_symlink() or not (path.is_dir() or path.is_file()):
        raise ValueError('invalid shard entry')
    if path.is_dir():
        if len(list(path.iterdir())) > 30:
            raise ValueError('oversized directory')
        continue
    size = path.stat().st_size
    if not 0 < size <= 15 * 1024**2:
        raise ValueError('invalid shard size')
    with path.open('rb') as stream:
        parts[str(path.relative_to(root))] = [size, hashlib.file_digest(stream, 'sha256').hexdigest()]
if len(parts) < 2:
    raise ValueError('missing shards')
manifest = Path('/tmp/fixture-shards.json')
if sys.argv[1] == 'save':
    manifest.write_text(json.dumps(parts))
elif json.loads(manifest.read_text()) != parts:
    raise ValueError('restored shards differ')
print('shards', len(parts), 'bytes', sum(entry[0] for entry in parts.values()))
SHARDS"""


# Admission pins HEAD. Check that no other commits or unreachable objects
# survived bootstrap using only object types and IDs.
XARRAY_CHECKOUT = """python3 - <<'CHECKOUT'
from subprocess import check_output

def git(*args):
    return check_output(['git', *args], text=True).strip()

base = git('rev-parse', 'HEAD')
objects = git('cat-file', '--batch-all-objects', '--batch-check=%(objecttype) %(objectname)').splitlines()
if (git('rev-parse', '--is-shallow-repository') != 'true' or git('remote') or git('tag')
        or [s for s in objects if s.startswith('commit ')] != ['commit ' + base]
        or git('rev-list', '--all', '--reflog') != base
        or {s.split()[1] for s in objects} != set(git('rev-list', '--objects', '--no-object-names', 'HEAD').splitlines())
        or git('status', '--porcelain', '--untracked-files=no')):
    raise ValueError('expected a clean isolated checkout')
print('isolated base', base)
CHECKOUT"""

XARRAY_REPRO = """baseline_shell=$$
(
python -m pytest --version || exit 126
python - <<'REPRO'
from pathlib import Path
import xarray as xr
if Path(xr.__file__).resolve().parent != Path('/testbed/xarray'):
    raise ValueError('wrong xarray import')
ds = xr.Dataset(coords={'a': ('x', [1, 2, 3]), 'b': ('x', ['a', 'b', 'c'])})
try:
    len(ds.set_index(z=['a', 'b']).reset_index('z', drop=True).data_vars)
except ValueError as exc:
    if str(exc) != '__len__() should return >= 0':
        raise
    print(exc)
else:
    raise ValueError('expected the baseline error')
REPRO
)"""

# The parent writes this marker and then runs the test patch. Neither change
# may be visible to the restored child.
XARRAY_BRANCH = """test "$baseline_shell" = "$$" && git diff --quiet HEAD -- &&
( set -C; echo LANE > /tmp/fixture-xarray ) && cat /tmp/fixture-xarray"""


def exp3_backbone(directory, contract):
    """Use ASB's pinned shell, finite pipeline fix and final source check."""
    from workload_registry import load_registry, prepare_workload

    if contract["manifest"]["task_id"] != XARRAY:
        raise ValueError("use a Bash JSONL for this task")
    workload = prepare_workload(load_registry()[XARRAY], inputs=directory)
    *steps, final = workload["steps"]
    # Check the historical edits before the official verifier replaces tests.
    expected, = final["output_check"]["contains"]
    rule = contract["verify"]
    rule["command"] = (f'(cd /testbed && test "$({final["command"]})" = {shlex.quote(expected)}) '
                       '|| exit 126\n' + rule["command"])
    rows = []
    for step in steps:
        env = ["env", *("-u" + k for k in step["unset_env"])]
        env.extend(f"{k}={v}" for k, v in step["env"].items())
        command = shlex.join([*env, "bash", "-o", "pipefail", "-c", step["command"]])
        rows.append(json.dumps(dict(command=command, expected_exit_code=step["expected_exit_code"])))
    return "\n".join(rows).encode()


class TraceReplies(FixedReplies):
    """One sequential path. Preserve Bash session boundaries from the source."""
    def __init__(self, data, cwd):
        self.commands, self.replies = {}, {}
        self.digest = sha256(data)
        self.expected = {}
        for line in data.splitlines():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("expected a Bash command object")
            command = row.get("command")
            wait = row.get("wait_ns", 0)
            if (row.get("tool", "bash") != "bash" or not isinstance(command, str)
                    or not command.strip() or "\x00" in command or type(wait) is not int or wait < 0):
                raise ValueError("expected a Bash command and nonnegative wait_ns")
            execution = row.get("execution", {})
            if execution in ({"mode": "subshell"}, {"mode": "bash", "shell_options": ["pipefail"]}):
                # Exp3 runs each action in a fresh pipefail shell. Public
                # subshell tools also discard cd, exports and shell options.
                shell = "bash -o pipefail" if execution["mode"] == "bash" else "bash"
                folder = row.get("cwd") or cwd
                if not isinstance(folder, str) or "\x00" in folder or not folder.startswith("/"):
                    raise ValueError("expected absolute Bash working directory")
                command = f"(cd {shlex.quote(folder)} && {shell} -c {shlex.quote(command)})"
            elif execution or row.get("cwd", cwd) != cwd:
                raise ValueError("unsupported Bash session or working directory")
            key = f"g0-r1-{len(self.commands) + 1}"
            self.commands[key] = command
            if row.get("expected_exit_code") is not None:
                self.expected[key] = row["expected_exit_code"]
            self.replies[key] = dict(call_ids=[key], observed_wait_ns=wait, finish_reason="tool_calls")
        if not self.commands:
            raise ValueError("empty trace")

    async def decide(self, messages, request_id, now):
        # Import the exact requested delay, excluding scheduling jitter on A.
        delay = self.replies[request_id]["observed_wait_ns"]
        reply = await super().decide(messages, request_id, now)
        reply.metadata["imported_wait_ns"] = delay
        return reply


class TaskReplies(FixedReplies):
    def __init__(self, task, *, c4_fork=False):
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
        elif task == C4 and c4_fork:
            turn(1, 1, C4_SCRIPTS)
            turn(1, 2, 'packing_shell=$$\n' + C4_PACK + ' &&\n' + C4_SHARDS.replace('MODE', 'save'))
            turn(1, 3, C4_UNPACK)
            turn(1, 4)
            turn(2, 3, 'test "$packing_shell" = "$$" &&\n(\n' +
                 C4_SHARDS.replace('MODE', 'check') + '\n) &&\n' + C4_UNPACK)
            turn(2, 4)
        elif task == C4:
            for branch in (1, 2):
                for number, command in enumerate((C4_SCRIPTS, C4_PACK, C4_UNPACK, None), 1):
                    turn(branch, number, command)
        elif task == XARRAY:
            turn(1, 1, XARRAY_CHECKOUT)
            turn(1, 2, XARRAY_REPRO)
            for branch, lane in ((1, "parent"), (2, "child")):
                turn(branch, 3, XARRAY_BRANCH.replace("LANE", lane))
                turn(branch, 4)
        else:
            raise ValueError(task)


class FixtureSampler(Sampler):
    async def run(self, workload, plan=None):
        result = await super().run(workload, plan)
        if isinstance(self.api, TraceReplies):
            exits = {e["payload"]["call_id"]: e["payload"]["expected"]["exit_code"]
                     for e in self.trace.events if e["kind"] == "TOOL"}
            result.update(returned_tools=len(exits), planned_tools=len(self.api.commands),
                          input_exit_differences=[k for k, v in self.api.expected.items() if exits.get(k) != v])
            if self.api.replies or exits.keys() != self.api.commands.keys() or result["unverified"]:
                result["status"] = "FAIL"
            return result

        baseline = self.meta["task_id"] == XARRAY
        # A passing verifier alone does not prove the earlier task commands ran.
        failures = [e["event_id"] for e in self.trace.events if e["kind"] == "TOOL"
                    and e["payload"]["expected"]["exit_code"] != 0]
        result.update(source="fixture", failed_tools=failures)
        if baseline:
            checks = [e["payload"]["verifier"] for e in self.trace.events if e["kind"] == "VERIFY"]
            result["baseline_verifiers"] = [dict(exit_code=v["exit_code"], **v.get("pytest", {})) for v in checks]
            if result["baseline_verifiers"] != [dict(exit_code=1, failed=12)] * 2 or result["verified_failures"] != 2:
                result["status"] = "FAIL"
        if (failures or self.api.replies or result["samples"] != 2
                or result["successes"] != (0 if baseline else 2) or result["requests"] != 0):
            result["status"] = "FAIL"
        return result


def fixture_limits(strategy):
    # Seed 1 retains turn 2 after packing C4 or reproducing the Xarray bug.
    fork = dict(branch_points=1, fanout=2, seed=1) if strategy == "branch-uniform" else {}
    return budgets(strategy, dict(group_size=2, max_live_vms=2, max_snapshots=int(strategy != "cold-grpo"),
                                  max_tools=4, max_turns=4, step_timeout_sec=900, **fork))


async def record(args):
    run_case = load_asb_runtime().run_case

    if args.c4_fork and (args.task != C4 or args.trace):
        raise ValueError("--c4-fork requires reshard-c4-data")
    strategy = "cold-grpo" if args.trace else STRATEGY[args.task]
    if args.c4_fork:
        strategy = "branch-uniform"
    contract = admit(inside(ROOT / "tasks", args.task), strategy, args.asset_cache)
    if args.trace:
        data = exp3_backbone(args.trace, contract) if args.trace.is_dir() else args.trace.read_bytes()
        replies = TraceReplies(data, contract["manifest"]["execution"]["cwd"])
        n = len(replies.commands)
        limits = budgets(strategy, dict(group_size=1, max_live_vms=1, max_snapshots=0,
                                        max_tools=n, max_turns=n, step_timeout_sec=600))
    else:
        replies = TaskReplies(args.task, c4_fork=args.c4_fork)
        limits = fixture_limits(strategy)
    options = backend_options(read_json(args.target), UPSTREAM, args)
    options["drop_host_caches"] = False
    target = resolve_target(UPSTREAM, options)
    meta = metadata("fixture-" + args.task, strategy, limits, replies.cfg, contract, target["build_id"])
    if args.trace:
        meta["input_trace_sha256"] = replies.digest
        meta["campaign_id"] += "-" + replies.digest[:12]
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
    if args.trace:
        fields += ("planned_tools", "returned_tools", "input_exit_differences")
    elif args.task == XARRAY:
        fields += ("baseline_verifiers",)
    print(json.dumps(dict(source="fixture", **{k: result[k] for k in fields if k in result})))
    return int(result["status"] != "PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", choices=sorted(p.name for p in (ROOT / "tasks").glob("*") if p.is_dir()),
                        required=True)
    parser.add_argument("--trace", type=Path, help="Bash JSONL with optional wait_ns, or the Xarray legacy_exp3 directory")
    parser.add_argument("--c4-fork", action="store_true", help="restore a second path from the packed shards")
    parser.add_argument("--asset-cache", type=Path, default=PUBLIC)
    add_a_arguments(parser)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.trace and args.task not in STRATEGY:
        parser.error("this task requires --trace")
    sys.exit(asyncio.run(record(args)))
