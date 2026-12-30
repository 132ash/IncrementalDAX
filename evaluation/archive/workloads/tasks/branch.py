"""Typed solver families for guided branching on the six data workloads.

The model picks an algorithm and an integer. Only validated names and numbers
reach the guest. Keep the historical releases, objective and artifact formats.
"""
from evaluation.archive.workloads.tasks import agent
from evaluation.workloads.tasks.c4.reference import _command

_PACK = {
    "greedy": "fill contiguous packs from the beginning",
    "reverse": "fit packs from the end, then serve them in forward order",
    "balanced": "target equal byte loads in the estimated number of packs, at least two for C4",
    "bisect": "recursively halve by record count until packs fit",
}
_FAMILIES = {
    "c4": _PACK,
    "maven": _PACK,
    "retail": {
        "head": "inspect the first rows",
        "stride": "sample uniformly at regular intervals",
        "edges": "combine the first and last rows",
        "geometric": "progressively increase the distance between samples",
    },
    "hf": {
        "row": "one peak per stored row",
        "column": "one peak per stored column",
        "tensor": "one shared peak per matrix",
        "block": "one peak per group of 16 consecutive stored rows",
    },
    "sqlite": {
        "margin": "average signed goal difference",
        "wins": "average the sign of the goal difference to discount blowouts",
        "capped": "clip each goal difference to [-2,2]",
        "venue": "adjust the historical margin and prediction for a home advantage of 0.4 goals",
    },
    "tokens": {
        "chunks": "non-overlapping 16-byte windows",
        "overlap": "16-byte windows at stride 8",
        "sparse": "every other 16-byte chunk",
        "dense": "16-byte windows at stride 4",
    },
}


def families(task):
    if task not in _FAMILIES:
        raise ValueError("unknown task")
    return tuple(_FAMILIES[task])


def domain(task):
    name, (lo, hi), _ = agent._spec(task, 0, "solve")
    return name, lo, hi


def schema(task, stage, kind, allowed=None):
    if kind == "publish":
        return agent.schema(task, stage, kind)
    name, (lo, hi), description = agent._spec(task, stage, kind)
    goal = agent._SPECS[task][0]
    if task == "hf":
        goal = goal.replace("per stored row ", "")
        description = description.replace("each row's", "each group's")
    if task == "retail":
        description += " Sample only within the first four times the row budget of training rows."
    choices = ". ".join(f'"{k}" {v}' for k, v in _FAMILIES[task].items()
                        if not allowed or k in allowed)
    return (f"{goal} Release {stage + 1}/4. {description} Choose a solver. {choices}. "
            f'Return only one JSON object with exactly two fields "family" (solver name) '
            f'and "{name}" (integer {lo} through {hi}, inclusive).')


def command(task, stage, kind, params):
    if kind == "publish":
        return agent.command(task, stage, kind, params)
    if kind != "solve":
        raise ValueError("unknown tool")
    return _candidate(task, stage, params, "solve")


def score(task, stage, params):
    return _candidate(task, stage, params, "score")


def verify(task, stage, params):
    return _candidate(task, stage, params, "verify")


artifact = agent.artifact


def _candidate(task, stage, params, operation):
    name, _, _ = domain(task)
    if type(params) is not dict or set(params) != {name, "family"} or params["family"] not in families(task):
        raise ValueError("invalid solver")
    family = params["family"]
    arg = {name: params[name]}
    cmd = agent._candidate(task, stage, arg, operation)
    if operation == "score" and task != "retail":
        return cmd
    if task in ("c4", "maven"):
        return _pack(cmd, operation, task, stage, family, params[name])
    if task == "retail":
        return _retail(cmd, family)
    if task == "hf":
        return _hf(cmd, family, operation)
    if task == "tokens":
        return _tokens(cmd, family, operation)
    return _sqlite(cmd, family, operation)


# Group whole records. Endpoints are chosen using catalog lengths alone.
# The verifier instead reconstructs the packed byte stream one record at a
# time, checking every digest, record boundary and the chosen transfer cap.
_PACKING = """
def groups(sizes):
    assert sizes and 0 < min(sizes) <= max(sizes) <= cap
    if family == 'bisect':
        def split(a, b):
            size = sum(sizes[a:b])
            if size <= cap:
                yield size
            else:
                m = (a+b)//2
                yield from split(a, m)
                yield from split(m, b)
        return list(split(0, len(sizes)))
    result = []
    remaining = sum(sizes)
    slots = max(2 if corpus else 1, (remaining+cap-1)//cap)
    current = 0
    for n in reversed(sizes) if family == 'reverse' else sizes:
        close = (family == 'balanced' and slots > 1 and current
                 and (2*current+n)*slots >= 2*remaining)
        if close or current+n > cap:
            result.append(current)
            remaining -= current
            slots -= 1
            current = 0
        current += n
    result.append(current)
    return result[::-1] if family == 'reverse' else result

parts = []
for j in range(stage+1):
    rows = manifest(j, True) if corpus else json.loads(Path(f'mirror-{j}.json').read_bytes())['members']
    sizes = [row[4] for row in rows if row[2] and row[4]]
    with open(f'valid-{j}.bin' if corpus else f'mirror-{j}.small', 'rb') as f:
        for size in groups(sizes):
            start = f.tell()
            data = f.read(size)
            assert len(data) == size
            parts.append([j, start, size, sha256(data).hexdigest()])
        assert not f.read(1)
if corpus:
    Path('delivery.json').write_text(json.dumps(parts))
else:
    Path('packs.json').write_text(json.dumps(dict(limit=cap//1024, packs=parts)))
print(len(parts), sum(p[2] for p in parts))
"""


def _pack(cmd, operation, task, stage, family, value):
    corpus = task == "c4"
    if operation == "solve":
        cap = value * (2**20 if corpus else 1024)
        return _command(f"stage, cap, family, corpus = {stage}, {cap}, {family!r}, {corpus}\n"
                        + (agent._C4_READ if corpus else "") + _PACKING)
    # The old oracle additionally required every pack to be forward-greedy.
    condition = ("if pos:\n                    assert prior + n > limit" if corpus else
                 "if off:\n                    assert prior + size > limit*1024")
    return agent._adapt(cmd, (condition, "pass"))


def _retail(cmd, family):
    # A bounded training window keeps the estimator independent of the test
    # tail. Skipped NDJSON lines are traversed, but never decoded as samples.
    return agent._adapt(cmd, ("rows = [json.loads(stream.readline()) for _ in range(n)]", f"""
                window = n if holdout else min(length, 4*limit)
                family = {family!r}
                if family == 'head' or n <= 1:
                    positions = set(range(n))
                elif family == 'stride':
                    positions = {{i*(window-1)//(n-1) for i in range(n)}}
                elif family == 'edges':
                    positions = set(range(n//2)) | set(range(window-(n-n//2), window))
                else:
                    positions = {{i + (window-n)*(2**i-1)//(2**(n-1)-1) for i in range(n)}}
                rows = []
                for i in range(max(positions, default=-1)+1):
                    line = stream.readline()
                    if i in positions:
                        rows.append(json.loads(line))
                assert len(rows) == n"""))


def _hf(cmd, family, operation):
    # Quantize in the stored layout. Repeated scales of a row block are
    # represented by one value on disk, including the final partial block.
    if operation == "solve":
        peaks = {
            "row": "np.abs(x).max(axis=1, keepdims=True)",
            "column": "np.abs(x).max(axis=0, keepdims=True)",
            "tensor": "np.abs(x).max(keepdims=True)",
            "block": "np.maximum.reduceat(np.abs(x).max(axis=1), np.arange(0, len(x), 16))[:, None]",
        }
        edits = [("np.abs(x).max(axis=1, keepdims=True)", peaks[family])]
        if family == "block":
            edits += [("q = np.rint(x / scale)", "expanded = scale.repeat(16, axis=0)[:len(x)]\n"
                                               "        q = np.rint(x / expanded)"),
                      ("np.abs(x - q * scale)", "np.abs(x - q * expanded)")]
        return agent._adapt(cmd, *edits)
    expected = {
        "row": "np.maximum(x.max(axis=1), -x.min(axis=1))[:, None]",
        "column": "np.maximum(x.max(axis=0), -x.min(axis=0))[None, :]",
        "tensor": "np.array([[max(x.max(), -x.min())]], dtype='<f4')",
        "block": "np.array([[np.max(np.abs(x[i:i+16]))] for i in range(0, len(x), 16)])",
    }
    expanded = "scales[np.arange(len(x)) // 16]" if family == "block" else "scales"
    return agent._adapt(cmd, (
        "scales = np.frombuffer(f.read(4 * len(x)), dtype='<f4')\n"
        "        maximum = np.maximum(np.maximum(x.max(axis=1), -x.min(axis=1)), np.float32(1e-15))",
        f"maximum = np.maximum({expected[family]}, np.float32(1e-15))\n"
        "        scales = np.frombuffer(f.read(4 * maximum.size), dtype='<f4').reshape(maximum.shape)"),
        ("x / scales[:, None]", f"x / {expanded}"),
        ("q * scales[:, None]", f"q * {expanded}"))


def _tokens(cmd, family, operation):
    stride = {"chunks": 16, "overlap": 8, "sparse": 32, "dense": 4}[family]
    if operation == "solve":
        return agent._adapt(cmd, ("fingerprints(ref, 16)", f"fingerprints(ref, {stride})"),
                            ("ref[k*16:k*16+16]", f"ref[k*{stride}:k*{stride}+16]"))
    return agent._adapt(cmd, ("total = len(ref)//16", f"total = len(range(0, len(ref)-15, {stride}))"),
                        ("range(0, 16*total, 16)", f"range(0, len(ref)-15, {stride})"))


def _sqlite(cmd, family, operation):
    # Each player contributes 1/11 of a forecast. Correct for the venue
    # on both sides, subtracting the home effect before estimating form.
    home = 4400 if family == "venue" else 0
    if operation == "solve":
        margin = {
            "margin": "1000 * margin",
            "wins": "CASE WHEN margin>0 THEN 1000 WHEN margin<0 THEN -1000 ELSE 0 END",
            "capped": "1000 * max(-2, min(2, margin))",
            "venue": "1000 * margin - 400",
        }[family]
        return agent._adapt(cmd, ("1000 * sum(side * margin)", f"sum(side * ({margin}))"),
                            ("sum(side * coalesce(rating, 0))", f"sum(side * coalesce(rating, 0)) + {home}"))
    # Refit from training rows without the SQL expressions used by solve.
    margin = {
        "margin": "1000 * d",
        "wins": "1000 * ((d > 0) - (d < 0))",
        "capped": "1000 * max(-2, min(2, d))",
        "venue": "1000 * d - 400",
    }[family]
    return agent._adapt(cmd, (
        "form = {p: int(1000 * diff / (games + prior)) for p, diff, games in\n"
        "            db.execute('SELECT player, sum(margin*side), count(*) FROM starts WHERE test=0 GROUP BY player')}",
        "totals, games = Counter(), Counter()\n"
        "    for p, side, d in db.execute('SELECT player, side, margin FROM starts WHERE test=0'):\n"
        f"        totals[p] += side * ({margin})\n"
        "        games[p] += 1\n"
        "    form = {p: int(totals[p] / (n_games + prior)) for p, n_games in games.items()}"),
        ("value = estimates[game]", f"value = estimates[game] + {home}"))
