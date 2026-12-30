"""Typed source inspection and patch search on the two pinned SWE checkouts.

Each branch synthesizes a repair from the model's selected expressions. A failed
behavioral check lowers its rank. Verification checks the recorded outcome, so
failed hypotheses remain replayable and can be refined in subsequent stages.
"""
import json
import shlex

from evaluation.workloads.tasks.django.contract import CASES as _DJANGO_CASES, GOAL as _DJ_GOAL, SOURCE as _DJ
from evaluation.workloads.tasks.xarray.contract import CASES as _XARRAY_CASES, GOAL as _XR_GOAL, SOURCE as _XR

_SOURCE = {"django": _DJ, "xarray": _XR}
_GOAL = {"django": _DJ_GOAL, "xarray": _XR_GOAL}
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
