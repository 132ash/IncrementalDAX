"""Profiles shared by the build, collector and measurement entry points."""
from copy import deepcopy

UPSTREAM = 'agentenv-upstream'
MAIN_BACKENDS = (UPSTREAM, 'overlaybd-preserve', 'idax-full')
# Guest sysctls set by the integrated tools image before the user disk mount.
GUEST_LIMITS = {
    'tools_readahead_kib': ('/sys/block/vda/queue/read_ahead_kb', 128),
    'root_readahead_kib': ('/sys/block/vdb/queue/read_ahead_kb', 128),
    'percpu_pagelist_high_fraction': ('/proc/sys/vm/percpu_pagelist_high_fraction', 128),
}
# Diagnostic only. AgentENV uses the same ioEngine setting for the root disk,
# RAM snapshots, image conversion and resize. Fork costs can include RAM I/O.
OVERLAYBD_BUFFERED = 'overlaybd-buffered'
# A separate warm-cache experiment. Read-only mappings can serve eligible
# requests even though the payload file descriptors are opened O_DIRECT.
OVERLAYBD_RESIDENT = 'overlaybd-resident'
IO_DIAGNOSTICS = (OVERLAYBD_BUFFERED, OVERLAYBD_RESIDENT)


def require_upstream(name):
    if name != UPSTREAM:
        raise ValueError('sampling, continuation and reference replay require ' + UPSTREAM)
    return get_profile(name)


FULL_ENV = dict(IDAX_INCREMENTAL_SEAL='on', IDAX_BROKER_IMPL='rust',
                IDAX_NATIVE_COMBINED_START='on', IDAX_COMPACT_MODE='auto',
                IDAX_COMPACT_SELECTIVE='on', IDAX_CAPTURE_HANDOFF='on',IDAX_RAM_ZEROED='on')
PROFILES = {
    UPSTREAM: dict(storage_mode='overlaybd', damon=False, ksm=False, env={}),
    'overlaybd-preserve': dict(storage_mode='overlaybd', damon=False, ksm=False, env={}),
    OVERLAYBD_BUFFERED: dict(storage_mode='overlaybd', damon=False, ksm=False, env={}),
    OVERLAYBD_RESIDENT: dict(storage_mode='overlaybd', damon=False, ksm=False,
                            env={'IDAX_RESIDENT_READS': '1'}),
    'overlaybd-damon': dict(storage_mode='overlaybd', damon=True, ksm=False, env={}),
    'overlaybd-ksm': dict(storage_mode='overlaybd', damon=False, ksm=True, env={}),
    'idax-static-base': dict(storage_mode='idax', damon=False, ksm=False,
                             env=dict(FULL_ENV, IDAX_INCREMENTAL_SEAL='off')),
    'idax-full': dict(storage_mode='idax', damon=False, ksm=False, env=FULL_ENV),
}
ABLATIONS = {'idax-no-zeroed': {'IDAX_RAM_ZEROED': 'off'},
             'idax-no-handoff': {'IDAX_CAPTURE_HANDOFF': 'off'},
             'idax-full-suffix': {'IDAX_COMPACT_SELECTIVE': 'off'}}
KSM_SETTINGS = {'default': dict(pages_to_scan=100, sleep_millisecs=20),
                'aggressive': dict(pages_to_scan=10000, sleep_millisecs=1)}


def get_profile(name, *, ksm='default', damon=None):
    if name not in PROFILES and name not in ABLATIONS:
        raise ValueError('unknown MicroVM backend: ' + name)
    value = deepcopy(PROFILES['idax-full' if name in ABLATIONS else name])
    value['env'].update(ABLATIONS.get(name, {}))
    if ksm not in KSM_SETTINGS:
        raise ValueError('unknown KSM policy')
    value.update(name=name, isolation='microvm', body_direct_io=name != OVERLAYBD_BUFFERED, ksm_policy=ksm,
                 durable_flush=True, free_page_reporting='unknown',
                 ksm_settings=dict(KSM_SETTINGS[ksm]) if value['ksm'] else {},
                 damon_parameters=dict(damon or {}),
                 boot_args_append='damon_reclaim.enabled=' + ('Y' if value['damon'] else 'N'))
    value['build_flavor'] = 'upstream' if name == UPSTREAM else 'integrated'
    if name == UPSTREAM:
        value.update(body_direct_io='unknown', durable_flush='unknown', boot_args_append='')
    return value
