"""Declarative MicroVM baselines and reversible host parameter leases."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import time

FULL_ENV = dict(IDAX_INCREMENTAL_SEAL='on', IDAX_BROKER_IMPL='rust',
                IDAX_NATIVE_COMBINED_START='on', IDAX_COMPACT_MODE='auto',
                IDAX_COMPACT_SELECTIVE='on', IDAX_CAPTURE_HANDOFF='on',IDAX_RAM_ZEROED='on')
PROFILES = {
    'overlaybd-preserve': dict(storage_mode='overlaybd', damon=False, ksm=False, env={}),
    'overlaybd-damon': dict(storage_mode='overlaybd', damon=True, ksm=False, env={}),
    'overlaybd-ksm': dict(storage_mode='overlaybd', damon=False, ksm=True, env={}),
    'idax-static-base': dict(storage_mode='idax', damon=False, ksm=False,
                             env=dict(FULL_ENV, IDAX_INCREMENTAL_SEAL='off')),
    'idax-full': dict(storage_mode='idax', damon=False, ksm=False, env=FULL_ENV),
}
EXTERNAL_PROFILES = {
    'e2b': dict(storage_mode='e2b', isolation='microvm', external_baseline=True,
                damon=False, ksm=False, ksm_settings={}, env={}),
}
ABLATIONS = {'idax-no-zeroed': {'IDAX_RAM_ZEROED': 'off'},
             'idax-no-handoff': {'IDAX_CAPTURE_HANDOFF': 'off'},
             'idax-full-suffix': {'IDAX_COMPACT_SELECTIVE': 'off'}}
KSM_SETTINGS = {'default': dict(pages_to_scan=100, sleep_millisecs=20),
                'aggressive': dict(pages_to_scan=10000, sleep_millisecs=1)}


def get_profile(name, *, ksm='default', damon=None):
    if name in EXTERNAL_PROFILES:
        if damon or ksm != 'default':
            raise ValueError('E2B does not support DAMON or KSM tuning')
        return dict(deepcopy(EXTERNAL_PROFILES[name]), name=name)
    if name not in PROFILES and name not in ABLATIONS:
        raise ValueError('unknown MicroVM backend: ' + name)
    value = deepcopy(PROFILES['idax-full' if name in ABLATIONS else name])
    value['env'].update(ABLATIONS.get(name, {}))
    if ksm not in KSM_SETTINGS:
        raise ValueError('unknown KSM policy')
    value.update(name=name, isolation='microvm', body_direct_io=True,ksm_policy=ksm,
                 durable_flush=True, free_page_reporting=True,
                 ksm_settings=dict(KSM_SETTINGS[ksm]) if value['ksm'] else {},
                 damon_parameters=dict(damon or {}),
                 boot_args_append='damon_reclaim.enabled=' + ('Y' if value['damon'] else 'N'))
    return value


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
