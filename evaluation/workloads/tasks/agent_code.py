"""Typed source inspection and patch search on the two pinned SWE checkouts.

Each branch synthesizes a repair from the model's selected expressions. A failed
behavioral check lowers its rank. Verification checks the recorded outcome, so
failed hypotheses remain replayable and can be refined in subsequent stages.
"""
import json
import shlex


_DJ = "django/db/migrations/operations/models.py"
_XR = "xarray/core/dataset.py"
_SOURCE = {"django": _DJ, "xarray": _XR}
_GOAL = {
    "django": "Django #16819. Optimize AddIndex followed by RemoveIndex while preserving unrelated operations.",
    "xarray": "Xarray #6992. Repair Dataset.reset_index so DataVariables length and coordinate membership "
              "remain valid after dropping or converting indexes.",
}
# Each stage offers a different set of source queries. Inspect the inherited
# working tree, including any selected patch, without executing arbitrary text.
_FOCUS = {
    "django": (
        {"addition": (_DJ, "class AddIndex("), "removal": (_DJ, "class RemoveIndex(")},
        {"optimizer": ("django/db/migrations/optimizer.py", "def optimize_inner("),
         "dependencies": (_DJ, "class IndexOperation(")},
        {"fallback": ("django/db/migrations/operations/base.py", "def reduce("),
         "renaming": (_DJ, "class RenameIndex(")},
        {"tests": ("tests/migrations/test_optimizer.py", "def test_"),
         "candidate": (_DJ, "class RemoveIndex(", -18)},
    ),
    "xarray": (
        {"reset": (_XR, "def reset_index("), "length": (_XR, "class DataVariables(")},
        {"caller": ("xarray/core/dataarray.py", "def reset_index("),
         "replacement": (_XR, "return self._replace(variables, coord_names=coord_names, indexes=indexes)", -16)},
        {"setting": (_XR, "def set_index("), "levels": (_XR, "def reorder_levels(")},
        {"tests": ("xarray/tests/test_dataset.py", "def test_reset_index("),
         "candidate": (_XR, "def reorder_levels(", -17)},
    ),
}
_MATCH = ("exact", "fold", "ignore")
_OPTIONS = {
    "django": {"model": _MATCH, "index": _MATCH},
    "xarray": {"include": ("old", "new", "both"), "filter": ("none", "remaining", "dropped")},
}
_PATCH = {
    "django": "Choose how AddIndex.reduce should match a following RemoveIndex. "
              "For each name, exact compares literally, fold compares lowercase names, ignore skips the check. "
              "Matched pairs cancel. Other pairs use the superclass.",
    "xarray": "Choose the new coordinate set. Start from old coordinate names, new variable names or "
              "the union of both. Then apply no filter (none), intersect with surviving variable names "
              "(remaining), or subtract removed variable names (dropped).",
}
_CASES = {
    "django": ("cancel matching pair and preserve a different index", "distinguish models and model casing",
               "honor barriers and reversed order", "preserve index casing and trailing unrelated operations"),
    "xarray": ("drop or retain a simple index", "preserve variables and auxiliary coordinates",
               "convert a multilevel index and retain its levels", "reset a level while retaining other coordinates"),
}


def _options(task, stage, kind):
    if task not in _SOURCE or type(stage) is not int or not 0 <= stage < 4:
        raise ValueError("unknown task or stage")
    if kind == "publish":
        return {"focus": tuple(_FOCUS[task][stage])}
    if kind == "solve":
        return _OPTIONS[task]
    raise ValueError("unknown tool")


def schema(task, stage, kind):
    fields = _options(task, stage, kind)
    options = ". ".join(f'"{key}" must be one of {json.dumps(values)}' for key, values in fields.items())
    action = ("Choose a source excerpt to inspect before making the repair."
              if kind == "publish" else _PATCH[task] + " Each proposal replaces the previous repair.")
    return (f"{_GOAL[task]} Stage {stage + 1}/4. {action} "
            f"Maximize passing behavioral probes across this and prior stages. "
            f"New checks for this stage cover {_CASES[task][stage]}. "
            f"Return only one JSON object with exactly these fields. {options}.")


def _validate(task, stage, kind, params):
    choices = _options(task, stage, kind)
    if (type(params) is not dict or params.keys() != choices.keys()
            or any(type(params[k]) is not str or params[k] not in values for k, values in choices.items())):
        raise ValueError("bad arguments for code tool")


def _run(task, body):
    interpreter = "/opt/miniconda3/envs/testbed/bin/python" if task == "xarray" else "python"
    # Do not cache modified modules between hypotheses, even for equal-size edits.
    return shlex.join([interpreter, "-B", "-c", "from pathlib import Path\n" + body])


def _inspect(task, stage, focus):
    path, marker, *offset = _FOCUS[task][stage][focus]
    return _run(task, f"""
source = Path({path!r})
lines = source.read_text().splitlines()
hits = [i for i, line in enumerate(lines) if {marker!r} in line]
assert hits
start = max(0, hits[-1] + {offset[0] if offset else 0})
print(source, start + 1)
print('\\n'.join(lines[start:start+26])[:1200])
""")


def _django_patch(params):
    comparisons = ["isinstance(operation, RemoveIndex)"]
    for key, left, right in (("model", "self.model_name", "operation.model_name"),
                             ("index", "self.index.name", "operation.name")):
        match = params[key]
        if match != "ignore":
            suffix = ".lower()" if match == "fold" else ""
            comparisons.append(f"{left}{suffix} == {right}{suffix}")
    predicate = " and ".join(comparisons)
    method = f"""
    def reduce(self, operation, app_label):
        if {predicate}:
            return []
        return super().reduce(operation, app_label)
"""
    return f"""
marker = '\\n\\nclass RemoveIndex(IndexOperation):'
assert original.count(marker) == 1
proposed = original.replace(marker, {method!r} + marker)
"""


def _xarray_patch(params):
    start = {"old": "set(self._coord_names)", "new": "set(new_variables)",
             "both": "(set(new_variables) | self._coord_names)"}[params["include"]]
    tail = {"none": "", "remaining": " & set(variables)", "dropped": " - set(drop_variables)"}[params["filter"]]
    return f"""
begin = original.index('    def reset_index(')
end = original.index('    def reorder_levels(', begin)
body = original[begin:end]
marker = 'coord_names = set(new_variables) | self._coord_names'
assert body.count(marker) == 1
proposed = original[:begin] + body.replace(marker, 'coord_names = {start}{tail}') + original[end:]
"""


_DJANGO_CASES = """
from django.conf import settings
settings.configure(INSTALLED_APPS=[])
import django
django.setup()
from django.db import migrations as m, models
from django.db.migrations.optimizer import MigrationOptimizer
from django.db.migrations.operations import models as module
assert Path(module.__file__).resolve() == target.resolve()
a = m.AddIndex('Pony', models.Index(fields=['weight'], name='pony_idx'))
b = m.RemoveIndex('Pony', 'pony_idx')
def expect(label, ops, expected):
    result = MigrationOptimizer().optimize(ops, 'app')
    passed[label] = result == expected
expect('cancel', [a, b], [])
other = m.RemoveIndex('Pony', 'other')
expect('other_index', [a, other], [a, other])
if stage >= 1:
    foreign = m.RemoveIndex('Horse', 'pony_idx')
    expect('foreign_model', [a, foreign], [a, foreign])
    expect('model_case', [a, m.RemoveIndex('pony', 'pony_idx')], [])
if stage >= 2:
    barrier = m.RunPython(m.RunPython.noop)
    expect('barrier', [a, barrier, b], [a, barrier, b])
    expect('reverse', [b, a], [b, a])
if stage >= 3:
    upper = m.RemoveIndex('Pony', 'PONY_IDX')
    expect('index_case', [a, upper], [a, upper])
    unrelated = m.AddIndex('Horse', models.Index(fields=['age'], name='age_idx'))
    expect('unrelated', [a, b, unrelated], [unrelated])
"""


_XARRAY_CASES = """
import xarray as xr
from xarray.core import dataset as module
assert Path(module.__file__).resolve() == target.resolve()
def expect(label, ds, name, drop, coords, data):
    try:
        out = ds.reset_index(name, drop=drop)
        passed[label] = (out._coord_names == coords and set(out._variables) == coords | data
                         and len(out.data_vars) == len(data) and set(out.data_vars) == data
                         and all(out[k].values.tolist() == ds[k].values.tolist() for k in data))
    except (ValueError, KeyError):
        passed[label] = False
simple = xr.Dataset(coords={'x': [1, 2, 3], 'y': ('x', [4, 5, 6])}).set_index(x='y')
expect('drop', simple, 'x', True, set(), set())
expect('retain', simple, 'x', False, {'x'}, set())
if stage >= 1:
    aux = xr.Dataset({'v': ('x', [4, 9])}, coords={'x': [5, 6], 'z': ('x', [1, 2])})
    expect('payload', aux, 'x', True, {'z'}, {'v'})
    expect('auxiliary', aux, 'x', False, {'x', 'z'}, {'v'})
if stage >= 2:
    multi = xr.Dataset(coords={'a': ('x', [1, 2]), 'b': ('x', ['c', 'd'])}).set_index(x=['a', 'b'])
    expect('levels', multi, 'x', False, {'a', 'b', 'x'}, set())
if stage >= 3:
    expect('partial_drop', multi, 'a', True, {'x', 'b'}, set())
"""


def _candidate(task, stage, params, verify):
    _validate(task, stage, "solve", params)
    patch, cases = ((_django_patch, _DJANGO_CASES) if task == "django" else (_xarray_patch, _XARRAY_CASES))
    return _run(task, f"""
import json, subprocess
from hashlib import sha256
stage = {stage}
target = Path({_SOURCE[task]!r})
original = subprocess.check_output(['git', 'show', 'HEAD:' + str(target)]).decode()
{patch(params)}
if {verify}:
    assert target.read_text() == proposed
else:
    target.write_text(proposed)
passed = {{}}
{cases}
evidence = dict(stage=stage, source=sha256(target.read_bytes()).hexdigest(), passed=passed)
report = Path('.agent-regression.json')
if {verify}:
    assert json.loads(report.read_bytes()) == evidence
else:
    report.write_text(json.dumps(evidence, sort_keys=True))
print(sum(passed.values()), len(passed), json.dumps(passed, sort_keys=True))
""")


def command(task, stage, kind, params):
    if kind == "publish":
        _validate(task, stage, kind, params)
        return _inspect(task, stage, params["focus"])
    _options(task, stage, kind)
    return _candidate(task, stage, params, False)


def score(task, stage, params):
    _validate(task, stage, "solve", params)
    return _run(task, f"""
import json
from hashlib import sha256
report = json.loads(Path('.agent-regression.json').read_bytes())
assert report['stage'] == {stage}
assert report['source'] == sha256(Path({_SOURCE[task]!r}).read_bytes()).hexdigest()
print(sum(report['passed'].values()))
""")


def verify(task, stage, params):
    return _candidate(task, stage, params, True)


def artifact(task):
    if task not in _SOURCE:
        raise ValueError("unknown task")
    return _run(task, f"from hashlib import sha256\nprint(sha256(Path({_SOURCE[task]!r}).read_bytes()).hexdigest())")
