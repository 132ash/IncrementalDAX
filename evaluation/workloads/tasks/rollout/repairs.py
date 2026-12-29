"""Use the existing behavior cases on the working tree without synthesizing a patch."""

from ..agent_code import _DJANGO_CASES, _GOAL, _SOURCE, _XARRAY_CASES


def definition(task):
    if task == "django":
        interpreter = "python"
        checks = "cancel other_index foreign_model model_case barrier reverse index_case unrelated"
        cases = _DJANGO_CASES
    else:
        interpreter = "/opt/miniconda3/envs/testbed/bin/python"
        checks = "drop retain payload auxiliary levels partial_drop"
        cases = _XARRAY_CASES
    return dict(
        prompt=f"""{_GOAL[task]} Work in /testbed using {interpreter}. Deliver the fix in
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
target = Path({_SOURCE[task]!r})
stage = 3
{cases}
if nonempty(Path('regression.py')):
    result = run(sys.executable, '-B', '-X', 'pycache_prefix=/dev/null', 'regression.py')
    passed['regression'] = result.returncode == 0
""",
    )
