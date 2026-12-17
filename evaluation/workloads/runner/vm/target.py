"""Resolve build artifacts, compatible storage and the service environment."""
import json
from math import isfinite
import os
from pathlib import Path
import subprocess

from ..backends import a_options, get_profile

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
    flavor = get_profile(backend)['build_flavor']
    root = Path(target.get('idax_root', SANDBOX)).resolve(strict=True)
    base = root / 'build'
    if any(target.get(k) for k in ('hf_counters', 'hf_zero', 'performance_build')):
        raise ValueError('retired build selector')
    if target.get('fair'):
        if target.get('branching_zero') and flavor == 'integrated':
            if target.get('optimization_build') != 'opt19-next':
                raise ValueError('expected the current integrated evaluation build')
            base /= 'opt19-next'
        else:
            base /= 'fair'
    path = base / flavor / 'build-manifest.json'
    manifest, paths = runtime_artifacts(backend, path)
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
    from ..backends import IDAX
    from ..policy import COMPACT
    if (target.get('fair') is not True or target.get('branching_zero') is not True
            or target.get('optimization_build') != 'opt19-next' or profile['name'] != IDAX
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
