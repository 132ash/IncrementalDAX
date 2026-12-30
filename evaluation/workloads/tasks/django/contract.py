"""Delivery check on the original django checkout."""
SOURCE = "django/db/migrations/operations/models.py"
GOAL = 'Django #16819. Optimize AddIndex followed by RemoveIndex while preserving unrelated operations.'

CASES = """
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


def definition():
    interpreter = "python"
    checks = "cancel other_index foreign_model model_case barrier reverse index_case unrelated"
    return dict(
        prompt=f"""{GOAL} Work in /testbed using {interpreter}. Deliver the fix in
the current checkout and include a runnable regression.py at the repository
root that reproduces the issue on the original version, checks the expected
behavior and exits zero only on success. Demonstrate the regression and
the result of the fix in your session.""",
        files=["regression.py"],
        python=interpreter,
        checks=checks + " regression",
        body=f"""
sys.path.insert(0, os.getcwd())
sys.pycache_prefix = '/dev/null'
target = Path({SOURCE!r})
stage = 3
{CASES}
if nonempty(Path('regression.py')):
    result = run(sys.executable, '-B', '-X', 'pycache_prefix=/dev/null', 'regression.py')
    passed['regression'] = result.returncode == 0
""",
    )
