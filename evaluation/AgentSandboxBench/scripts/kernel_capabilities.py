"""Guest features are probed, never inferred from a release label alone."""
import json
import hashlib
from pathlib import Path

ALLOWED_KERNEL_PREFIXES = ('6.1.175', '6.18.0-agentenv-nestedvirt', '6.19.9')


def supported_release(release, prefixes=ALLOWED_KERNEL_PREFIXES):
    return any(release == p or release.startswith(p + '-') or release.startswith(p + '+')
               for p in prefixes)


def detect_guest_capabilities(release, proc_root=Path('/proc'), sys_root=Path('/sys')):
    proc_root, sys_root = Path(proc_root), Path(sys_root)
    return dict(release=release, supported_release=supported_release(release),
                has_damon_reclaim=(sys_root/'module/damon_reclaim/parameters/enabled').is_file(),
                has_asb_pagecache=(proc_root/'asb_pagecache').exists(),
                has_kcore=(proc_root/'kcore').exists())


def load_kernel_profile(path):
    value = dict(path) if isinstance(path, dict) else json.loads(Path(path).read_text())
    for key in ('guest_kernel_path', 'expected_release_prefix'):
        if not isinstance(value.get(key), str) or not value[key]:
            raise ValueError('kernel profile requires ' + key)
    for key in ('damon_supported', 'asb_pagecache_supported'):
        if type(value.get(key)) is not bool:
            raise ValueError('kernel profile requires boolean ' + key)
    if not supported_release(value['expected_release_prefix']):
        raise ValueError('unsupported guest kernel profile')
    return value


def verify_kernel_artifact(profile):
    """Live runs require an exact build pin; schema-only offline checks do not."""
    expected=profile.get('sha256')
    if not expected or len(expected)!=64:raise ValueError('live guest kernel requires a SHA-256 build pin')
    digest=hashlib.sha256()
    with Path(profile['guest_kernel_path']).open('rb') as stream:
        if stream.read(4)!=b'\x7fELF':raise ValueError('Firecracker guest kernel must be ELF')
        stream.seek(0)
        for block in iter(lambda:stream.read(1<<20),b''):digest.update(block)
    if digest.hexdigest()!=expected:raise ValueError('guest kernel bytes differ from pinned profile')
    return expected


def verify_census_helper(target, profile):
    """Bind both uploaded helper bytes and their layout to the verified Guest."""
    helper = Path(target['guest_census_helper'])
    expected = profile.get('guest_census_helper_sha256')
    kernel = profile.get('sha256')
    if (not isinstance(kernel,str) or len(kernel)!=64 or
            target.get('guest_census_kernel_sha256') != kernel or
            profile.get('guest_census_kernel_sha256') != kernel):
        raise ValueError('guest census must be attested against the exact kernel build')
    if not expected or hashlib.sha256(helper.read_bytes()).hexdigest() != expected:
        raise ValueError('guest census helper bytes differ from attestation')
    return helper
