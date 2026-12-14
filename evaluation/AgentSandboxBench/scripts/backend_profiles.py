"""Declarative MicroVM baselines and reversible host parameter leases."""
from contextlib import contextmanager
from pathlib import Path
import sys
import time

# Historical ASB scripts run with scripts/ as their only import path.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.rollout.backends import IDAX, get_profile


def legacy_profile(name, policy='default'):
    """Keep the historical KSM suite separate from build-bound campaigns."""
    profile = get_profile(IDAX)
    if name == IDAX:
        return profile
    if name != 'overlaybd-ksm' or policy not in ('default', 'aggressive'):
        raise ValueError('unknown legacy profile')
    pages, delay = (100, 20) if policy == 'default' else (10000, 1)
    return dict(profile, name=name, storage_mode='overlaybd', env={}, ksm=True, ksm_policy=policy,
                ksm_settings=dict(pages_to_scan=pages, sleep_millisecs=delay))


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
