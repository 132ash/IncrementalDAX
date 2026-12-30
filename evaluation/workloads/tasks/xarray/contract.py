"""Delivery check on the original xarray checkout."""
SOURCE = "xarray/core/dataset.py"
GOAL = 'Xarray #6992. Repair Dataset.reset_index so DataVariables length and coordinate membership remain valid after dropping or converting indexes.'

CASES = """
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


def definition():
    interpreter = "/opt/miniconda3/envs/testbed/bin/python"
    checks = "drop retain payload auxiliary levels partial_drop"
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
