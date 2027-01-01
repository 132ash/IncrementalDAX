"""Delivery contracts for independent shells on pinned images."""

import shlex
from hashlib import sha256
from pathlib import Path
from textwrap import indent

from evaluation.workloads.inputs import workload
from evaluation.workloads.tasks.maven.contract import MAVEN
from evaluation.workloads.tasks.c4.contract import C4
from evaluation.workloads.tasks.pdf.contract import PDF
from evaluation.workloads.tasks.cython.contract import definition as cython
from evaluation.workloads.tasks.fasttext.contract import FASTTEXT
from evaluation.workloads.tasks.xarray.contract import definition as xarray

SCREENING = {"pdf": PDF, "cython": cython(), "fasttext": FASTTEXT}


def private_input(base, task):
    """The distribution contains only a filename and hash, never the private set."""
    entry = SCREENING.get(task, {}).get("private")
    if entry is None:
        return None
    name, digest = entry
    path = Path(base) / "verifier" / name
    if path.resolve(strict=True) != path or sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("wrong verifier input for " + task)
    return path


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


def _check(names, code, precheck=""):
    return (_HEADER + precheck + f"passed = dict.fromkeys({names.split()!r}, False)\ntry:\n"
            + indent(code.strip(), "    ") + "\nexcept Exception:\n    pass\n" + _RESULT)


def _digest(files, *, checkout=False):
    """Hash only the registered deliverables and optional Python changes."""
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


def task_spec(task, *, legacy_probe=False):
    """Return fixed commands independent of the agent's current directory."""
    definitions = {
        **SCREENING, "maven": MAVEN, "c4": C4, "xarrayclean": xarray(),
    }
    if task not in definitions:
        raise ValueError(f"unknown rollout task: {task}")
    definition = cython(legacy=True) if task == "cython" and legacy_probe else definitions[task]
    result = shell_spec(workload(task)["cwd"], definition, checkout=task == "xarrayclean")
    if task in ("pdf", "cython"):
        folder, base, patterns = {
            "pdf": (".", workload(task)["spec"]["base_commit"], ["*.js", "*.mjs", "*.json"]),
            "cython": ("pyknotid", workload(task)["spec"]["base_commit"], ["*.py", "*.pyx", "*.pxd"]),
        }[task]
        result["artifact"] = _artifact_command(definition, result["cwd"], folder, base, patterns)
    if "private" in definition:
        result["private"] = list(definition["private"])
    return result


def _artifact_command(spec, cwd, folder, base, patterns):
    source = _HEADER + f"""
items = {{}}
for name in {spec['files']!r}:
    if nonempty(Path(name)):
        items[name] = sha256(Path(name).read_bytes()).hexdigest()
diff = run('git', '-C', {folder!r}, 'diff', '--no-ext-diff', '--no-color', {base!r}, '--', *{patterns!r})
if not diff.returncode and diff.stdout:
    items['tracked'] = sha256(diff.stdout).hexdigest()
print(sha256(json.dumps(items, sort_keys=True).encode()).hexdigest() if items else 'ABSENT')
"""
    return "(cd -- " + shlex.quote(cwd) + " && " + shlex.join(["python3", "-I", "-B", "-c", source]) + ")"


def shell_spec(cwd, spec, *, checkout=False):
    """Use identical verifier and artifact framing for the standalone client check."""
    interpreter = spec.get("python", "python3")

    def command(source):
        return "(cd -- " + shlex.quote(cwd) + " && " + shlex.join(
            [interpreter, "-I", "-B", "-c", source]) + ")"

    verify_input = ""
    if "private" in spec:
        name, digest = spec["private"]
        verify_input = (f"if sha256(Path('/opt/asb-input/{name}').read_bytes()).hexdigest() != {digest!r}:\n"
                        "    raise SystemExit('wrong terminal verifier input')\n")
    check = command(_check(spec["checks"], spec["body"], verify_input))
    final = spec.get("final")
    return dict(cwd=cwd, prompt=spec["prompt"], check=check,
                verify=command(_check(*final)) if final else check,
                artifact=command(_digest(spec["files"], checkout=checkout)))
