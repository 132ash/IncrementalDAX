"""Delivery contracts for independent shells on the eight pinned images."""

import shlex
from textwrap import indent

from ...inputs import workload
from . import data, packaging, repairs

# Only failures inside the application check become an unsuccessful delivery.
# A missing verifier, interpreter, or working directory fails the operation.
_HEADER = """import json, os, subprocess, sys, tempfile
from hashlib import sha256
from pathlib import Path

def run(*args, data=None):
    return subprocess.run(args, input=data if data is not None else b'',
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)

def nonempty(path):
    return path.is_file() and not path.is_symlink() and path.stat().st_size > 0
"""

_RESULT = """
print(json.dumps(dict(score=sum(passed.values()), passed=all(passed.values()),
                      checks=passed), sort_keys=True, separators=(',', ':')))
"""


def _check(names, code):
    return (_HEADER + f"passed = dict.fromkeys({names.split()!r}, False)\ntry:\n"
            + indent(code.strip(), "    ") + "\nexcept Exception:\n    pass\n" + _RESULT)


def _digest(files, *, checkout=False):
    """Hash the small delivery entry points, never generated datasets or models."""
    return _HEADER + f"""
items = {{}}
for name in {files!r}:
    path = Path(name)
    if nonempty(path):
        items[name] = sha256(path.read_bytes()).hexdigest()
if {checkout!r}:
    diff = run('git', 'diff', '--no-ext-diff', '--no-color', 'HEAD', '--', '*.py')
    if diff.returncode:
        raise SystemExit('failed to identify working tree')
    if diff.stdout:
        items['tracked'] = sha256(diff.stdout).hexdigest()
print(sha256(json.dumps(items, sort_keys=True).encode()).hexdigest() if items else 'ABSENT')
"""


def task_spec(task):
    """Return fixed commands independent of the agent's current directory."""
    definitions = {
        "maven": packaging.MAVEN, "c4": packaging.C4, "hf": data.HF,
        "tokens": data.TOKENS, "retail": data.RETAIL, "sqlite": data.SQLITE,
    }
    if task in ("django", "xarray"):
        definitions[task] = repairs.definition(task)
    if task not in definitions:
        raise ValueError(f"unknown rollout task: {task}")
    spec = definitions[task]
    cwd = workload(task)["cwd"]
    interpreter = spec.get("python", "python3")

    def command(source):
        return "(cd -- " + shlex.quote(cwd) + " && " + shlex.join(
            [interpreter, "-I", "-B", "-c", source]) + ")"

    check = command(_check(spec["checks"], spec["body"]))
    final = spec.get("final")
    return dict(cwd=cwd, prompt=spec["prompt"], check=check,
                verify=command(_check(*final)) if final else check,
                artifact=command(_digest(spec["files"], checkout=task in ("django", "xarray"))))
