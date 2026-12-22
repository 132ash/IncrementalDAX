"""Resolve build artifacts, compatible storage and the service environment."""
import json
from math import isfinite
import os
from pathlib import Path
import re
import subprocess

from ..backends import (AHEAD_BUILD, COLD_BUILD, COMBINED_BUILDS, DERIVATIVES, TUNING_COMPONENTS, FAST_BUILD, HOST_BUILD, HOST_PARENT, IDAX, LATE_BUILD, STANDARD_BUILDS,
                        RAM_BUILDS, REPORT_BUILD, SEQUENTIAL_BUILD, VERSION_BUILD, VERSION_MODES, a_options, get_profile, version_options)

SANDBOX = Path(__file__).resolve().parents[4] / 'IDAX_sandbox'
IMAGE_CACHE = Path(__file__).resolve().parents[3] / 'AgentSandboxBench/.artifacts/prepared-caches'


def memory_cap_bytes(gib):
    """memory.max is page-granular. Use the largest whole pages within the budget."""
    page = os.sysconf('SC_PAGE_SIZE')
    if not isfinite(gib) or gib * 2**30 < page:
        raise ValueError('memory cap must be finite and at least one page')
    return int(gib * 2**30) // page * page


def _volume(path):
    """Identify the mount that will contain a new backend directory without creating it."""
    parent = path.resolve()
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir():
        raise ValueError(f'storage parent is not a directory: {parent}')
    raw = subprocess.check_output(['findmnt', '--json', '--target', parent,
                                   '--output', 'ID,MAJ:MIN,FSTYPE'], text=True, env={'LC_ALL': 'C'})
    mount, = json.loads(raw)['filesystems']
    return mount['id'], dict(device=mount['maj:min'], filesystem=mount['fstype'])


def storage_layout(backend, target):
    """Check hardlink compatibility before image conversion or service startup."""
    default = Path(target.get('idax_root', SANDBOX)) / 'runtime'
    runtime = Path(target.get('runtime_root', default)).resolve()
    cache = Path(target.get('image_cache_root', IMAGE_CACHE)).resolve()
    run_mount, run_info = _volume(runtime / backend)
    cache_mount, cache_info = _volume(cache / backend)
    # Bind mounts may share st_dev but still reject link(2) with EXDEV.
    if run_mount != cache_mount or run_info != cache_info:
        raise ValueError('runtime_root and image_cache_root must share one filesystem and mount for hardlinks')
    storage = dict(runtime=run_info, image_cache=cache_info)
    if 'storage' in target and target['storage'] != storage:
        raise ValueError('runtime or image cache device changed after planning')
    return dict(runtime_root=str(runtime), image_cache_root=str(cache), storage=storage,
                default_storage=runtime == default.resolve() and cache == IMAGE_CACHE.resolve())


def resolve_target(backend, target):
    """Never complete a partial manifest from another tree."""
    from IDAX_sandbox.scripts.configure import runtime_artifacts
    from .host_source import policy
    host_mode = policy(target, backend)
    flavor = get_profile(backend)['build_flavor']
    root = Path(target.get('idax_root', SANDBOX)).resolve(strict=True)
    base = root / 'build'
    if any(target.get(k) for k in ('hf_counters', 'hf_zero', 'performance_build')):
        raise ValueError('retired build selector')
    if target.get('optimization_build') == LATE_BUILD and (
            backend != IDAX or target.get('fair') is not True or target.get('branching_zero') is not True):
        raise ValueError('late binding requires a dedicated integrated C target')
    if 'version_mode' in target or target.get('optimization_build') == VERSION_BUILD:
        if (target.get('fair') is not True or target.get('branching_zero') is not True
                or backend != IDAX or target.get('optimization_build') != VERSION_BUILD
                or target.get('version_mode') not in VERSION_MODES):
            raise ValueError('version reclamation requires a declared integrated C target')
    if target.get('fair'):
        if target.get('branching_zero') and flavor == 'integrated':
            if target.get('optimization_build') not in ('opt19-next', VERSION_BUILD, LATE_BUILD, HOST_BUILD, *STANDARD_BUILDS):
                raise ValueError('expected the current integrated evaluation build')
            base /= target['optimization_build']
        else:
            base /= 'fair'
    path = base / flavor / 'build-manifest.json'
    manifest, paths = runtime_artifacts(backend, path)
    if host_mode and manifest.get('host_source_policy') != 1:
        raise ValueError('build lacks explicit KVM source policy')
    if 'standard_prefault' in target:
        record = manifest.get('standard_kvm', {})
        if record.get('build') != target['optimization_build'] or manifest.get('parent_build_id') != HOST_PARENT:
            raise ValueError('wrong standard KVM installation or parent')
        if (record.get('restore_order') != target.get('restore_order') or ('restore_order' in target
                and not re.fullmatch('[0-9a-f]{64}', record.get('standard_build_id', '')))):
            raise ValueError('wrong restore experiment or original guest build')
        build = target['optimization_build']
        families = (
            ('sequential', (SEQUENTIAL_BUILD, *RAM_BUILDS)),
            ('sparse', RAM_BUILDS),
            ('ahead', (AHEAD_BUILD, *COMBINED_BUILDS)),
            ('report', (REPORT_BUILD, *COMBINED_BUILDS)),
            ('combined', COMBINED_BUILDS),
        )
        features = DERIVATIVES.get(build, ())
        for flag in TUNING_COMPONENTS:
            if (flag in record) != (flag in features) or (flag in features and record[flag] is not True):
                raise ValueError('unexpected tuning feature ' + flag)
        for flag, family in families:
            if (flag in record) != (build in family) or (flag in record and record[flag] is not True):
                raise ValueError('unexpected standard KVM field ' + flag)
        for parent, family in (
                ('fast_build_id', (SEQUENTIAL_BUILD, *RAM_BUILDS)),
                ('sequential_build_id', RAM_BUILDS),
                ('sparse_build_id', (AHEAD_BUILD, REPORT_BUILD, *COMBINED_BUILDS)),
                ('ahead_build_id', COMBINED_BUILDS),
                ('report_build_id', COMBINED_BUILDS),
                ('combined_build_id', DERIVATIVES)):
            if (parent in record) != (build in family) or (
                    parent in record and not re.fullmatch('[0-9a-f]{64}', record[parent])):
                raise ValueError('wrong derivative field ' + parent)
        if build in (COLD_BUILD, FAST_BUILD, SEQUENTIAL_BUILD, *RAM_BUILDS):
            fast = build != COLD_BUILD
            if (not re.fullmatch('[0-9a-f]{64}', record.get('restore_build_id', ''))
                    or (fast and (record.get('fast_path') is not True or 'file_advice' in record))
                    or (not fast and (record.get('file_advice') != 'madvise' or 'fast_path' in record))):
                raise ValueError('wrong derivative of the restore build')
        elif any(k in record for k in ('file_advice', 'restore_build_id', 'fast_path')):
            raise ValueError('unexpected derivative of the restore build')
    elif 'standard_kvm' in manifest:
        raise ValueError('standard KVM build requires an explicit mode')
    if target.get('backend', backend) != backend or target.get('build_id', manifest['build_id']) != manifest['build_id']:
        raise ValueError('target belongs to a different backend or build')
    if 'damon_parameters' in target:
        raise ValueError('use a_damon with the locked upstream parameters')
    for key in ('drop_host_caches', 'require_prepared'):
        if type(target.get(key, False)) is not bool:
            raise ValueError(key + ' must be a JSON boolean')
    if target.get('service_template'):
        raise ValueError('manifest runs do not accept external service templates')
    for key, name in [('server', 'server'), ('cli', 'aenv')]:
        if key in target and Path(target[key]).resolve() != Path(paths[name]):
            raise ValueError('binary override differs from manifest: ' + key)
    kernel = dict(guest_kernel_path=paths['kernel'], expected_release_prefix=manifest['expected_release_prefix'],
                  sha256=manifest['artifacts']['kernel']['sha256'],
                  damon_supported=True, asb_pagecache_supported=False)
    result = dict(target, backend=backend, build_id=manifest['build_id'], build_flavor=flavor,
                  manifest_path=str(path), artifacts=paths, idax_root=str(root), envd_version=manifest['envd_version'],
                  kernel_profile=kernel, tools_version=manifest['tools_version'],
                  server=paths['server'], cli=paths['aenv'])
    result.update(a_options(target))
    result.update(storage_layout(backend, result))
    result.setdefault('drop_host_caches', False)
    result.setdefault('require_prepared', False)
    for key in ('guest_census_helper', 'guest_census_kernel_sha256'):
        result.pop(key, None)
    return result


def capture_options(target, profile):
    from ..policy import COMPACT
    if (target.get('optimization_build') == VERSION_BUILD and profile['name'] == IDAX
            and target.get('fair') is True and target.get('branching_zero') is True):
        expected = version_options(target['version_mode'], trace=target['version_trace'],
                                   root=Path(target['runtime_root']).parent)
        if target['capture_options'] != expected:
            raise ValueError('invalid version policy')
        return expected
    if (target.get('fair') is not True or target.get('branching_zero') is not True
            or target.get('optimization_build') not in ('opt19-next', LATE_BUILD) or profile['name'] != IDAX
            or target['capture_options'] != COMPACT):
        raise ValueError('invalid compact handoff policy')
    return COMPACT


def validate_profile(profile, target=None):
    expected = get_profile(profile['name'], fair=(target or {}).get('fair', False), **a_options(target or {}))
    if target and 'capture_options' in target:
        # Only a declared, independently built capture experiment may change these.
        expected['env'].update(capture_options(target, expected))
    if profile != expected:
        raise ValueError('backend profile mismatch')


def service_environment(profile, port, token, credentials_root, home):
    allowed = ('PATH', 'LANG', 'LC_ALL', 'HOME', 'TMPDIR', 'RUST_LOG', 'TZ')
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(API_ADDR=f'127.0.0.1:{port}', AENV_API_KEY=token, XDG_CONFIG_HOME=str(credentials_root))
    if profile['storage_mode'] == 'idax':
        env.update(profile['env'])
        env['IDAX_IMAGE_GC'] = 'on'
        if 'IDAX_NATIVE_GC_TRACE' in profile['env']:
            env['IDAX_GC_TRACE'] = str(Path(home)/'native-gc-trace.jsonl')
    elif profile['env']:
        raise ValueError('upstream AgentENV requires an unmodified environment')
    return env
