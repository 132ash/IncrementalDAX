"""Lock the four-way guest parameters and verify their cold and inherited state."""
import json
from pathlib import Path
import re
import tomllib
import uuid

from ..backends import GUEST_LIMITS
from ..events import check, identity

# Extracted from config/default.toml at AgentENV 69097cfab4318594ef783d17b7b235553b149d20.
BASE = 'console=ttyS0 reboot=k panic=1 pci=off mitigations=off init=/init'
STATIC_ARGS = ('page_reporting.page_reporting_order=6 damon_reclaim.enabled=Y '
               'damon_reclaim.min_age=100000 damon_reclaim.quota_ms=20 '
               'damon_reclaim.quota_sz=1073741824 damon_reclaim.quota_reset_interval_ms=500 '
               'damon_reclaim.wmarks_high=990 damon_reclaim.wmarks_mid=990 '
               'damon_reclaim.wmarks_low=200 damon_reclaim.skip_anon=Y '
               'damon_reclaim.wmarks_interval=1000000')
UPSTREAM_KERNEL = '6.18.0-agentenv-nestedvirt'
ARP_NOTIFY = 'sysctl.net.ipv4.conf.all.arp_notify=1'
PREFIXES = ('damon_reclaim.', 'page_reporting.')
COUNTERS = ('nr_reclaim_tried_regions', 'bytes_reclaim_tried_regions', 'nr_reclaimed_regions',
            'bytes_reclaimed_regions', 'nr_quota_exceeds')


def _params(args):
    values = {}
    for word in args.split():
        if word.startswith(PREFIXES):
            key, sep, value = word.partition('=')
            check(sep and value and key not in values, 'empty or duplicate guest parameter ' + key)
            values[key] = value
    return values


def check_upstream(path):
    """Compare the pinned common configuration with the actual upstream source."""
    args = tomllib.loads(Path(path).read_text())['firecracker']['boot_args']
    actual = _params(args)
    check(actual == _params(STATIC_ARGS), 'locked AgentENV DAMON/page reporting parameters differ')
    return actual


def boot_args(memory_mib):
    # Firecracker x86_64 leaves a 1 GiB MMIO hole above 3 GiB. Restrict to this plan.
    check(memory_mib in (2048, 8192, 16384), 'unexpected fair guest RAM size')
    end = (memory_mib + (1024 if memory_mib > 3072 else 0)) << 20
    return (f'{BASE} {STATIC_ARGS} damon_reclaim.monitor_region_start=4096 '
            f'damon_reclaim.monitor_region_end={end}')


def configure_damon(config, memory_mib, upstream=False):
    """Set both bounds explicitly. The locked upstream preserves nonzero bounds."""
    fc = config['firecracker']
    base = ' '.join(word for word in fc['boot_args'].split() if not word.startswith(PREFIXES))
    check(base == BASE, 'unexpected non-DAMON boot arguments')
    fc['boot_args'] = boot_args(memory_mib)
    # Both AgentENV binaries enable free page reporting in configure_microvm.
    return config


# This is sent only to an owned guest. Check the existing user disk directly,
# including on restores, without a sync, drop_caches or a probe before TOOL.
PROBE = r'''# ASB_CAPABILITIES
import json, os, stat
from pathlib import Path

def read(path):
    return path.read_text().strip() if path.is_file() else None

def number(path):
    text = read(path)
    return int(text) if text is not None else None

def parameter(key):
    module, name = key.split('.')
    return read(Path('/sys/module')/module/'parameters'/name)

actual = {k: parameter(k) for k in %r}
counters = {k: number(Path('/sys/module/damon_reclaim/parameters')/k) for k in %r}
limits = {k: number(Path(v)) for k, v in %r.items()}
root, token, cold = %r
path = '/.ablation-cow-' + root
flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if cold else 0)
fd = os.open(path, flags, 0o600)
try:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_dev != os.stat('/dev/vdb').st_rdev or info.st_nlink != 1:
        raise RuntimeError('probe file is not private to guest user root')
    before = os.pread(fd, 33, 0).decode()
    if before == ('' if cold else root):
        if os.pwrite(fd, token.encode(), 0) != len(token):
            raise RuntimeError('short isolation probe write')
    after = os.pread(fd, 33, 0).decode()
finally:
    os.close(fd)
print(json.dumps(dict(**limits, has_asb_pagecache=Path('/proc/asb_pagecache').exists(),
    has_kcore=Path('/proc/kcore').exists(), guest_kernel_release=os.uname().release,
    cmdline=read(Path('/proc/cmdline')), has_damon_reclaim=actual['damon_reclaim.enabled'] is not None,
    damon_enabled=actual['damon_reclaim.enabled'], kdamond_pid=number(Path('/sys/module/damon_reclaim/parameters/kdamond_pid')),
    damon_actual=actual, damon_counters=counters, isolation=dict(before=before, after=after, inode=info.st_ino))))
'''


def _delta(first, last):
    return {k: last[k] - first[k] if first[k] is not None and last[k] is not None else None
            for k in COUNTERS}


async def sample_guest(backend, sid, memory_mib, root=None):
    """Check the guest at boot, after verification, or when retiring a search node."""
    expected = _params(boot_args(memory_mib))
    token = uuid.uuid4().hex
    original = root['isolation']['token'] if root else token
    probe = PROBE % (tuple(expected), COUNTERS, {k: v[0] for k, v in GUEST_LIMITS.items()},
                     (original, token, root is None))
    result = await backend.command('exec', sid, '--', 'python3', '-I', '-B', '-S', '-c', probe)
    data = json.loads(result['stdout'])
    data.update(sandbox_id=backend.sandbox_ids[sid], damon_expected=expected)
    data['isolation']['token'] = token
    if root:
        # This includes the shared prefix. Never sum across sibling branches.
        data['damon_delta_from_cold'] = _delta(root['damon_counters'], data['damon_counters'])
    return data


def _validate_guest(guest, vm, release, root=None):
    expected = _params(boot_args(vm['memory_mib']))
    check(guest['sandbox_id'] == vm['sandbox_id'] and guest['guest_kernel_release'] == release,
          'guest identity differs from VM')
    check(guest['cmdline'].split()[:len(vm['boot_args'].split())] == vm['boot_args'].split()
          and _params(guest['cmdline']) == expected, 'guest cmdline differs from Firecracker')
    check(guest['damon_actual'] == guest['damon_expected'] == expected
          and guest['has_damon_reclaim'] is True and guest['damon_enabled'] == 'Y'
          and type(guest['kdamond_pid']) is int and guest['kdamond_pid'] > 0,
          'guest DAMON parameters or worker differ from locked configuration')
    counts = guest['damon_counters']
    check(set(counts) == set(COUNTERS)
          and all(v is None or (type(v) is int and v >= 0) for v in counts.values()),
          'invalid guest DAMON counters')
    file = guest['isolation']
    check(re.fullmatch('[0-9a-f]{32}', file['token']) and file['after'] == file['token']
          and type(file['inode']) is int and file['inode'] > 0, 'private write readback failed')
    if root is None:
        check(file['before'] == '', 'unexpected cold root probe contents')
    else:
        check(file['before'] == root['isolation']['token'] and file['inode'] == root['isolation']['inode'],
              'guest did not inherit the private root contents')
        check(guest['damon_delta_from_cold'] == _delta(root['damon_counters'], counts),
              'guest DAMON counter delta differs')


class GuestChecks:
    """Link cold receipts to snapshots by ID, even when a child saves again."""
    def __init__(self, vms, capabilities, memory_mib, upstream, *, check_exits=False):
        self.vms, self.capabilities = vms, capabilities
        self.memory_mib, self.upstream = memory_mib, upstream
        self.release = UPSTREAM_KERNEL if upstream else '6.19.9-idax-asb-guest'
        self.branches, self.snapshots, self.verified = {}, {}, set()
        self.tokens = set()
        self.check_exits = check_exits
        self.checked = set()

    def root(self, row):
        return self.branches[(row['group_id'], row['branch_id'])][1]

    def needs_exit_check(self, row):
        return self.check_exits and row['sandbox_id'] not in self.checked

    def visit(self, row, *, record=False):
        kind = row['kind']
        key = (row['group_id'], row['branch_id'])
        if self.check_exits and (kind == 'RETIRE' or 'parent_retire' in row):
            vm, root = self.branches[key]
            check(vm['sandbox_id'] == row['sandbox_id'], 'retiring wrong guest')
            if self.needs_exit_check(row):
                sample = row.get('exit_guest_capabilities')
                check(sample, 'missing guest probe at search node exit')
                _validate_guest(sample, vm, self.release, root)
                self._unique_token(sample)
                self.checked.add(vm['sandbox_id'])
        if kind not in ('START', 'FORK', 'SNAPSHOT', 'VERIFY') or 'omitted' in row:
            return
        if kind in ('START', 'FORK'):
            sid = row['sandbox_id']
            vm, = [v for v in self.vms if v['sandbox_id'] == sid]
            boot = boot_args(self.memory_mib)
            suffix = vm['boot_args'][len(boot):].split()
            check(vm['free_page_reporting'] is True and vm['cold'] is (kind == 'START')
                  and vm['memory_mib'] == self.memory_mib and vm['boot_args'].startswith(boot + ' ip=')
                  and suffix[1:] == ([ARP_NOTIFY] if self.upstream else []),
                  'unexpected Firecracker boot arguments, free page reporting or memory size')
            if kind == 'START':
                root, = [g for g in self.capabilities if g['sandbox_id'] == sid]
                _validate_guest(root, vm, self.release)
                self._unique_token(root)
                self.checked.add(sid)
            else:
                parent, root = self.snapshots[row['snapshot_id']]
                check(vm['boot_args'] == parent['boot_args'], 'restore boot arguments differ from snapshot')
            if kind == 'FORK' and row['parent_branch_id'] == row['branch_id']:
                check(self.branches.get(key) == (parent, root) and key not in self.verified
                      and sid != parent['sandbox_id'], 'wrong parent guest replacement')
            else:
                check(key not in self.branches, 'duplicate guest branch')
            self.branches[key] = vm, root
        vm, root = self.branches[key]
        if record:
            row['guest_config_id'] = identity(root)
        check(row['guest_config_id'] == identity(root), 'wrong inherited guest configuration')
        if kind == 'SNAPSHOT':
            check(row['sandbox_id'] == vm['sandbox_id'] and row['snapshot_id'] not in self.snapshots,
                  'wrong guest snapshot owner')
            self.snapshots[row['snapshot_id']] = vm, root
        if kind == 'VERIFY':
            check(key not in self.verified, 'duplicate final guest verification')
            _validate_guest(row['guest_capabilities'], vm, self.release, root)
            self._unique_token(row['guest_capabilities'])
            self.verified.add(key)
            self.checked.add(vm['sandbox_id'])

    def _unique_token(self, sample):
        token = sample['isolation']['token']
        check(token not in self.tokens, 'duplicate private write token')
        self.tokens.add(token)


def audit_damon(result):
    """Recheck the guest command line, sysfs and write receipts without a live service."""
    from ..replay import physical_events
    evidence = result['evidence']
    checks = GuestChecks(evidence['vms'], result['guest_capabilities'], result['memory_mib'],
                         result['build_flavor'] == 'upstream', check_exits=result.get('damon_exit_checks', False))
    check(evidence['boot_args'] == boot_args(result['memory_mib'])
          and result['guest_kernel_release'] == checks.release
          and result['effective']['free_page_reporting'] is True and result['effective']['damon'] is True,
          'wrong guest config, kernel, free page reporting or DAMON')
    physical = physical_events(result['events'])
    for row in physical:
        checks.visit(row)
    launched = [row['sandbox_id'] for row in physical if row['kind'] in ('START', 'FORK')]
    if result.get('mode') == 'beam-search':
        terminals = {(r['group_id'], r['branch_id']) for r in physical if r['kind'] == 'TERMINAL'}
        check(checks.check_exits and terminals and checks.verified == terminals,
              'wrong beam guest verifications')
    else:
        check(checks.verified == checks.branches.keys() and len(checks.verified) == 4,
              'missing or extra guest receipt')
    check((not checks.check_exits or checks.checked == set(launched))
          and len(launched) == len(set(launched)) == len(evidence['vms'])
          and len(result['guest_capabilities']) == sum(v['cold'] for v in evidence['vms']),
          'missing or extra guest receipt')
