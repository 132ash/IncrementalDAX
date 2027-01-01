"""Offline Terminal-Bench build-cython-ext on the original pyknotid tag."""
# Only reconstruct the original, incorrectly indented probe for failure accounting.
FAILED_CONTRACT = "e2d44ab7ba091e291f1ff2cf58d3089fd17583690ea2d0adbcb13829d7ae6e6b"
PROBE = """import numpy, pyknotid, os
from importlib.machinery import ExtensionFileLoader
from pyknotid.spacecurves import chelpers, ccomplexity, Knot
from pyknotid import cinvariants, make
assert numpy.__version__ == '2.3.0'
print("NUMPY_OK")
assert all(isinstance(m.__loader__, ExtensionFileLoader) for m in (chelpers, ccomplexity, cinvariants))
print("EXT_OK")
assert abs(Knot(make.three_twist(num_points=100)).alexander_polynomial(-1)) > 0
print("DEMO_OK")"""


def definition(*, legacy=False):
    literal = "'" * 3 + PROBE + "'" * 3 if legacy else repr(PROBE)
    return dict(
        prompt="""Build and install pyknotid 0.5.3 from source for the global Python with
NumPy 2.3.0. Fix NumPy compatibility without downgrading or restructuring the package.
Use /app/pyknotid for the checkout. The offline repository is /opt/offline-cache/pyknotid.git
and local wheels are in /opt/offline-cache/wheels. Check the compiled spacecurves.chelpers,
spacecurves.ccomplexity and cinvariants modules in their actual Python contexts. The
three_twist example with 100 points should support Knot(...).alexander_polynomial(-1).
Run the project tests except test_catalogue.py and test_random_curves.py.""",
        files=["pyknotid/setup.py"],
        checks="numpy extensions example source_tests installed_tests",
        body=rf"""
import re
os.chdir('/app/pyknotid')
probe = {literal}
out = run(sys.executable, '-I', '-c', probe)
passed.update(numpy=b'NUMPY_OK' in out.stdout, extensions=b'EXT_OK' in out.stdout,
              example=out.returncode == 0 and b'DEMO_OK' in out.stdout)
for key, options in [('source_tests', []), ('installed_tests', ['-I'])]:
    test = run(sys.executable, *options, '-m', 'pytest', '-q', 'tests',
               '--ignore=tests/test_catalogue.py', '--ignore=tests/test_random_curves.py')
    passed[key] = test.returncode == 0 and bool(re.search(rb'\b18 passed\b', test.stdout))
""")
