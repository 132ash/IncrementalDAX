"""Declarative MicroVM baselines and reversible host parameter leases."""
from contextlib import contextmanager
from pathlib import Path
import sys
import time

# Historical ASB scripts run with scripts/ as their only import path.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.workloads.runner.backends import get_profile
from evaluation.workloads.runner.vm.target import memory_cap_bytes

@contextmanager
def parameter_lease(settings):
    """Snapshot all values before mutation; restore even after partial application."""
    saved = {Path(p): Path(p).read_text() for p in settings}
    changed = []
    try:
        for path, value in settings.items():
            path = Path(path)
            changed.append(path)
            write_parameter(path,value)
        yield {str(p): v.strip() for p, v in saved.items()}
    finally:
        errors = []
        for path in reversed(changed):
            try:
                write_parameter(path,saved[path],restore=True)
            except (OSError, RuntimeError) as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError('parameter restoration failed: ' + '; '.join(errors))


def write_parameter(path,value,*,restore=False):
    """Some sysfs drivers apply limits asynchronously; require bounded convergence."""
    expected=str(value).strip();path.write_text(str(value) if restore else str(value)+'\n')
    deadline=time.monotonic()+1
    while path.read_text().strip()!=expected:
        if time.monotonic()>=deadline:raise RuntimeError('parameter readback differs: '+str(path))
        time.sleep(.02)


@contextmanager
def ksm_lease(profile, root=Path('/sys/kernel/mm/ksm')):
    root = Path(root)
    settings = {root/k: v for k, v in profile['ksm_settings'].items()}
    # run is applied last and restored first, before changing scan parameters.
    settings[root/'run'] = int(profile['ksm'])
    with parameter_lease(settings) as saved:
        yield saved
