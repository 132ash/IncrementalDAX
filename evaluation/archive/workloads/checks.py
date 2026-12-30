"""Public stage probes and host-side terminal oracles, supplied only on demand."""

import json
import shlex
from hashlib import sha256

DJ = """from django.conf import settings
settings.configure(INSTALLED_APPS=[])
import django
django.setup()
from django.db import migrations as m, models
from django.db.migrations.optimizer import MigrationOptimizer
def reduce(*ops):
    return MigrationOptimizer().optimize(list(ops), 'app')
a = m.AddIndex('Pony', models.Index(fields=['weight'], name='pony_idx'))
b = m.RemoveIndex('Pony', 'pony_idx')
print([type(op).__name__ for op in reduce(a,b)])
assert not reduce(a,b)
"""
DJ_MORE = """
other = m.RemoveIndex('Pony', 'other')
assert reduce(a,other) == [a,other]
barrier = m.RunPython(m.RunPython.noop)
assert reduce(a,barrier,b) == [a,barrier,b]
assert reduce(b,a) == [b,a]
"""
CARGO = "cargo build -q --locked --offline -p ruff_cli"
RUFF_TEST = "cargo test -q --locked --offline -p ruff_linter --lib -- logical::"
RUFF = """import subprocess
def lint(text):
    proc = subprocess.run(['target/debug/ruff','check','--isolated','--preview','--select','E251','-'],
        input=text, capture_output=True, text=True)
    print(proc.stdout,proc.stderr,end='')
    assert proc.returncode in (0,1)
    return proc.returncode
assert lint('print(f"{foo = }")') == 0
"""
RUFF_MORE = """
assert lint('print(f"{x = !r}", f"{y = }")') == 0
assert lint('print(x = 1)') == 1
assert lint('def f(x = 1): pass') == 1
assert lint('print(x=1)') == 0
"""
REGRESSION = {
    "django": "python tests/runtests.py migrations.test_optimizer --parallel 1 --verbosity 0",
    "ruff": RUFF_TEST,
}
SOURCE = {
    "django": "django/db/migrations/operations/models.py",
    "ruff": "crates/ruff_linter/src/rules/pycodestyle/rules/logical_lines/whitespace_around_named_parameter_equals.rs",
}


def python(script):
    return "python -c " + shlex.quote(script)


def behavior(name, hidden=False):
    if name == "django":
        return python(DJ + (DJ_MORE if hidden else ""))
    return CARGO + " && " + python(RUFF + (RUFF_MORE if hidden else ""))


def stage(name):
    return [
        behavior(name),
        REGRESSION[name],
        "git diff --check && ! git diff --quiet HEAD -- " + SOURCE[name],
    ]


def final(name):
    return "(" + behavior(name, True) + ") && (" + REGRESSION[name] + ")"


def reference(name, root):
    if name == "ruff":
        info = json.loads((root / "ruff.json").read_bytes())
        assert info["sha"] == "4454fbf7e58c8fcd52e3dae45539f9e890a30dfb"
        (f,) = [f for f in info["files"] if f["filename"] == SOURCE[name]]
        patch = "--- a/{0}\n+++ b/{0}\n{1}\n".format(f["filename"], f["patch"])
    else:
        file, digest = {
            "django": ("16819.diff", "633cd7b0d6f252968d51d6af0015a38c70fba1d6d69049f9e438f394ef6ca838"),
        }[name]
        data = (root / file).read_bytes()
        assert sha256(data).hexdigest() == digest
        patch = data.decode().partition("\ndiff --git")[0] + "\n"
    return "git apply - <<'PATCH'\n" + patch + "PATCH\n"


def acceptance(name, root):
    yield "versions", "git rev-parse HEAD && python -V && which python && df -h /testbed", 0
    if name == "ruff":
        yield "locked", "rustc -V && cargo -V && test ! -e target && " + CARGO, 0
    else:
        yield (
            "installed",
            'python -c "import '
            + name
            + ' as m; print(m.__version__, m.__file__)" && find . -name "*.so" | sort | head -30',
            0,
        )
    yield "defect", behavior(name), 1
    yield "existing", REGRESSION[name], 0
    yield "patch", reference(name, root), 0
    yield "fixed", final(name), 0
