"""Typed host-side tools for real model choices on the four-release workloads.

Only validated scalar arguments cross into the guest templates. The model may
select the layout and search a continuous integer range. Scoring, verification
and artifact collection stay outside its control.
"""
import shlex

from evaluation.workloads.tasks.c4 import c4_release
from evaluation.workloads.tasks.c4 import explore as c4
from evaluation.workloads.tasks.hf import explore as hf
from evaluation.workloads.tasks.maven import explore as maven
from evaluation.workloads.tasks.retail import explore as retail
from evaluation.workloads.tasks.sqlite import explore as sqlite
from evaluation.workloads.tasks.tokens import explore as tokens


_TASKS = dict(c4=c4, maven=maven, hf=hf, retail=retail, sqlite=sqlite, tokens=tokens)

# Task objective, publication parameter and tradeoff, solve parameter and objective.
_SPECS = {
    "c4": (
        "Publish a C4 text corpus in four releases with a stable training/validation split. "
        "Pack validation examples from all releases so far for two readers.",
        ("layout", ("flat", "split"),
         "flat uses one manifest for all files. split writes separate training and validation "
         "indexes for smaller reads at the cost of another file. Output: stage, records, "
         "train bytes, validation bytes, index digest."),
        ("cap_mib", (8, 32),
         "Maximum MiB per transfer. Records stay whole; each release starts a new shard. "
         "Shards go to the less loaded reader in catalog order. Maximize the smaller byte load "
         "(balance). Output: shard count, total bytes."),
    ),
    "maven": (
        "Publish an offline JVM mirror in four releases (JDK, com, Apache and remaining "
        "Maven artifacts). Transfer the small files in contiguous packs.",
        ("small_kib", (128, 512),
         "Put files up to this many KiB into the packed stream, keeping the rest individually "
         "addressable. Balance batching coverage against pack volume. Output: release, file count, "
         "small bytes, large bytes, index digest."),
        ("limit_kib", (512, 8192),
         "Maximum KiB per pack across the released mirror. Requests keep whole files in order "
         "and cannot cross releases. Minimize number of requests plus largest pack size in MiB. "
         "Output: limit, pack count, total bytes."),
    ),
    "sqlite": (
        "Release football matches in two-season pairs. Fit player form on the earlier season "
        "of each pair, then forecast later home wins, losses and draws from starting lineups.",
        ("index", ("player", "game", "none"),
         "Add a starts-table index by player for the fit, by game for prediction, or none to "
         "save build cost. Output: seasons, match count and rows inserted."),
        ("prior", (1, 48),
         "Pseudo-starts with zero goal difference per player. More shrinkage favors draws. "
         "Maximize correct predictions over all released pairs. Output: prior and predictions."),
    ),
    "hf": (
        "Export DistilBERT deployment weights in four shards. Calibrate symmetric INT8 scales "
        "per stored row on position embeddings and attention query projections.",
        ("layout", ("rows", "columns"),
         "Store matrices by inference rows or transpose to group inference columns under "
         "one scale per column. Output: stage, tensors, bytes and index digest."),
        ("clip_bp", (8500, 10000),
         "Keep this fraction in basis points of each row's absolute maximum. 10000 avoids "
         "clipping. Lower values increase resolution but saturate outliers. Minimize mean "
         "absolute error over released projections. Output: clip, tensors, elements."),
    ),
    "tokens": (
        "Build a literal overlap search index on SFT responses in four releases. Query reference "
        "answers against matching responses and same-domain negatives.",
        ("sort", ("quicksort", "mergesort"),
         "Sort 16-byte window fingerprints for lookup. Quicksort uses less scratch space. "
         "Mergesort preserves the order of repeated occurrences. Output: stage, reference "
         "count, text bytes and index bytes."),
        ("cutoff", (1, 100),
         "Minimum matching fraction of 16-byte chunks, in parts per thousand. Lower values "
         "raise recall but may increase false positives. Maximize correct classifications "
         "on released pairs. Output: cutoff, comparisons, positive predictions."),
    ),
    "retail": (
        "Export a retail warehouse in four releases and infer non-null constraints from "
        "a sample of each released table. Reserve the same unseen tail rows for evaluation.",
        ("order", ("forward", "reverse"),
         "Visit the training rows from the start or the end. This determines which rows "
         "inform the schema. Output: release, table count, records, bytes and digest."),
        ("rows", (4, 128),
         "Sample up to this many rows per table. Minimize 100000 times the held-out null "
         "violations plus sampled row count. Output: row limit, tables, cost and constraints."),
    ),
}


def _spec(task, stage, kind):
    if type(stage) is not int or not 0 <= stage < 4 or kind not in ("publish", "solve"):
        raise ValueError("unknown release or tool")
    if task not in _SPECS:
        raise ValueError("unknown task")
    return _SPECS[task][1 if kind == "publish" else 2]


def schema(task, stage, kind):
    name, choices, description = _spec(task, stage, kind)
    if type(choices[0]) is int:
        domain = f"an integer from {choices[0]} through {choices[1]}, inclusive"
    else:
        domain = "one of " + ", ".join(f'"{x}"' for x in choices)
    return (f"{_SPECS[task][0]} Release {stage + 1}/4. Use the {kind} tool. {description} "
            f'Return only one JSON object with exactly one field "{name}", whose value is {domain}.')


def _value(task, stage, kind, params):
    name, choices, _ = _spec(task, stage, kind)
    if type(params) is not dict or set(params) != {name}:
        raise ValueError(f"expected a single {name} parameter")
    value = params[name]
    if type(choices[0]) is int:
        valid = type(value) is int and choices[0] <= value <= choices[1]
    else:
        valid = type(value) is str and value in choices
    if not valid:
        raise ValueError(f"invalid {name}")
    return value


def _adapt(command, *edits):
    # Preserve the frozen workload templates, including the independent oracle.
    # Fail closed on template drift, and quote the entire source again.
    *argv, code = shlex.split(command)
    if argv not in (["python3", "-I", "-c"], ["python3", "-c"]):
        raise ValueError("unexpected guest interpreter")
    for original, replacement in edits:
        if code.count(original) != 1:
            raise ValueError("unexpected release template")
        code = code.replace(original, replacement)
    return shlex.join([*argv, code])


_C4_READ = """
def manifest(j, validation_only=False):
    validation = Path(f'valid-{j}.json')
    if validation_only and validation.exists():
        return json.loads(validation.read_bytes())
    rows = json.loads(Path(f'block-{j}.json').read_bytes())
    if validation.exists():
        rows.extend(json.loads(validation.read_bytes()))
        rows.sort(key=lambda row: row[0])
    return rows
"""
_C4_LOAD = "json.loads(Path(f'block-{j}.json').read_bytes())"
_C4_SPLIT = """
valid_rows = json.dumps([r for r in rows if r[2]]).encode()
train_rows = json.dumps([r for r in rows if not r[2]]).encode()
Path(f'valid-{i}.json').write_bytes(valid_rows)
Path(f'block-{i}.json').write_bytes(train_rows)
encoded = train_rows + valid_rows
"""


def _publish(task, stage, value):
    cmd = _TASKS[task].prepare(stage)
    if task == "c4":
        if value == "flat":
            return _adapt(cmd, (_C4_LOAD, "manifest(j)"),
                          ("if i + 1 == releases:", _C4_READ + "\nif i + 1 == releases:"))
        return _adapt(cmd, (_C4_LOAD, "manifest(j)"),
                      ("encoded = json.dumps(rows).encode()\nPath(f'block-{i}.json').write_bytes(encoded)",
                       _C4_READ + _C4_SPLIT))
    if task == "maven":
        return _adapt(cmd, ("member.size <= 256 * 1024", f"member.size <= {value} * 1024"),
                      ("dict(center=center, members=rows)", f"dict(small_kib={value}, members=rows)"))
    if task == "sqlite":
        if value == "none":
            return cmd
        return _adapt(cmd, ("db.commit()", f"db.execute('CREATE INDEX starters ON starts({value})')\ndb.commit()"))
    if task == "hf":
        if value == "rows":
            return cmd
        return _adapt(cmd, ("data = values.tobytes()", "data = values.T.tobytes()"),
                      ("dst.tell(), values.shape,", "dst.tell(), values.T.shape,"))
    if task == "tokens":
        return _adapt(cmd, ("keys.argsort()", f"keys.argsort(kind='{value}')"))
    if task == "retail":
        rows = "rows[:len(rows)-held]"
        return _adapt(cmd, ("tables = db.execute", "db.execute('SET enable_progress_bar=false')\ntables = db.execute"),
                      (rows, rows if value == "forward" else rows + "[::-1]"))
    raise ValueError("unknown task")


def _candidate(task, stage, params, operation):
    value = _value(task, stage, "solve", params)
    if task == "c4":
        if operation == "score":
            return _adapt(c4.score(stage, 0), (f"stage, cap = {stage}, {c4._limit(stage, 0)}",
                                              f"stage, cap = {stage}, {value}"))
        cmd = getattr(c4_release, operation)(stage, value)
        return _adapt(cmd, (_C4_LOAD, f"manifest(j, {operation == 'solve'})"),
                      ("release, limit =", _C4_READ + "\nrelease, limit ="))
    cmd = getattr(_TASKS[task], operation)(stage, 0)
    if task == "maven":
        if operation == "score":
            return cmd
        edits = [("center = catalog(stage)['center']\nstep = 512 >> stage\n"
                  "limit = max(256, center - step) if choice == 0 else center + step",
                  f"limit = {value}")]
        if operation == "verify":
            edits += [("large = end = 0", "large = end = 0\n    small_kib = catalog(j)['small_kib']"),
                      ("size <= 256 * 1024", "size <= small_kib * 1024")]
        return _adapt(cmd, *edits)
    if task == "sqlite":
        old = sqlite._open(stage, 0)
        policy = old[old.index("previous ="):old.index("def connect")]
        return _adapt(cmd, (policy, f"prior = {value}\n"))
    if task == "hf":
        return _adapt(cmd, (hf._policy(stage, 0), f"stage, clip = {stage}, {value}\n"))
    if task == "tokens":
        if operation == "score":
            return cmd
        old = tokens._CASES.split("def examples", 1)[0]
        return _adapt(cmd, (old, f"\ncutoff = {value}\n"))
    if task == "retail":
        old = retail._SAMPLE.split("def tables", 1)[0]
        return _adapt(cmd, (old, f"\nlimit = {value}\n"))
    raise ValueError("unknown task")


def command(task, stage, kind, params):
    if kind == "publish":
        return _publish(task, stage, _value(task, stage, kind, params))
    if kind == "solve":
        return _candidate(task, stage, params, "solve")
    raise ValueError("unknown tool")


def score(task, stage, params):
    return _candidate(task, stage, params, "score")


def verify(task, stage, params):
    return _candidate(task, stage, params, "verify")


def artifact(task):
    if task not in _SPECS:
        raise ValueError("unknown task")
    return _TASKS[task].artifact()
