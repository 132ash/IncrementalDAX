"""Lock the guest parameters and verify their cold and inherited state."""
import json
from pathlib import Path
import re
import tomllib
import uuid

from ..backends import CLEAR_BUILD, SHARED_READ_BUILDS, COMBINED_BUILDS, DERIVATIVES, READ_MODES, REPORT_BUILD, GUEST_LIMITS, HOST_BUILD, LATE_BUILD, STANDARD_BUILDS, STANDARD_GUEST, VERSION_BUILD
from ..events import check, identity
from .host_source import EXPEDITED_BUILDS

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
EXPEDITED_ARG = 'rcupdate.rcu_expedited=1'
RCU_PARAMS = ('rcu_expedited', 'rcu_normal', 'rcu_normal_after_boot')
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


def boot_args(memory_mib, *, expedited=False):
    # Firecracker x86_64 leaves a 1 GiB MMIO hole above 3 GiB. Restrict to this plan.
    check(type(memory_mib) is int and memory_mib in (768, 2048, 4096, 8192, 16384),
          'unexpected fair guest RAM size')
    end = (memory_mib + (1024 if memory_mib > 3072 else 0)) << 20
    return (f'{BASE} {STATIC_ARGS} damon_reclaim.monitor_region_start=4096 '
            f'damon_reclaim.monitor_region_end={end}' + (' ' + EXPEDITED_ARG if expedited else ''))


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
cache_fields = %r
if %r:
    limits['checkpoint_counts'] = list(map(int, parameter('page_reporting.checkpoint_counts').split()))
if cache_fields:
    # Add aggregate readback to the existing isolation check only. Counts
    # after fork include the common prefix and must not be summed across VMs.
    limits['native_cache'] = {k: parameter('native_cache.' + k) for k in cache_fields}
if %r:
    disk = Path('/sys/block/vdb')
    dev = read(disk/'dev')
    opts = {row[-1] for line in open('/proc/self/mountinfo')
            if (row := line.split())[2] == dev and row[-3] == 'ext4'}
    vm = Path('/proc/sys/vm')
    limits['version_disk'] = dict(device=dev, mounts=sorted(opts),
        limit=number(disk/'queue/discard_max_bytes'), stats=list(map(int, read(disk/'stat').split())),
        dirty={k:number(vm/k) for k in ('dirty_background_bytes','dirty_background_ratio',
            'dirty_ratio','dirty_bytes','dirty_writeback_centisecs','dirty_expire_centisecs')})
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


def check_rcu(data, expedited):
    # rcu_normal overrides the expedited boot setting, including after boot.
    args = [word for word in data['cmdline'].split() if word.startswith('rcupdate.')]
    expected = (int(expedited), 0, 0)
    check(args == ([EXPEDITED_ARG] if expedited else [])
          and all(type(data.get(k)) is int and data[k] == v for k, v in zip(RCU_PARAMS, expected)),
          'unexpected guest RCU settings')


async def sample_guest(backend, sid, memory_mib, root=None):
    """Check the guest at boot, after verification, or when retiring a search node."""
    expected = _params(boot_args(memory_mib))
    token = uuid.uuid4().hex
    original = root['isolation']['token'] if root else token
    target = getattr(getattr(backend, 'session', None), 'target', {})
    observe = ()
    if target.get('build_flavor') == 'integrated' and target.get('optimization_build') in (
            'opt19-next', VERSION_BUILD, LATE_BUILD, HOST_BUILD, *STANDARD_BUILDS):
        observe = ('dirty_gaps', 'gap_counts', 'full_overwrite', 'demand_batch',
                   'handoff_mode', 'handoff_counts', 'handoff_cost', 'count_writes',
                   'discard_handoff', 'discard_sample', 'discard_timeout', 'discard_reuse', 'discard_counts')
    if target.get('optimization_build') in (CLEAR_BUILD, *SHARED_READ_BUILDS):
        observe += ('clear_cache', 'clear_counts')
    if target.get('standard_prefault') in STANDARD_GUEST:
        observe += ('standard_prefault',)
    if target.get('standard_prefault') in READ_MODES:
        observe += ('standard_read_opt',)
    if "window" in DERIVATIVES.get(target.get("optimization_build"), ()):
        observe += ("standard_window_hits",)
    limits = {k: v[0] for k, v in GUEST_LIMITS.items()}
    features = DERIVATIVES.get(target.get('optimization_build'), ())
    if 'free_report' in features:
        limits['checkpoint_small_pages'] = '/sys/module/page_reporting/parameters/checkpoint_small_pages'
    if 'live_report' in features:
        limits['live_small_pages'] = '/sys/module/page_reporting/parameters/live_small_pages'
    observe_rcu = target.get('optimization_build') in EXPEDITED_BUILDS
    if observe_rcu:
        limits.update({k: '/sys/module/rcupdate/parameters/' + k for k in RCU_PARAMS})
    probe = PROBE % (tuple(expected), COUNTERS, limits, observe,
                     target.get('optimization_build') in (REPORT_BUILD, *COMBINED_BUILDS),
                     target.get('optimization_build') == VERSION_BUILD, (original, token, root is None))
    result = await backend.command('exec', sid, '--', 'python3', '-I', '-B', '-S', '-c', probe)
    data = json.loads(result['stdout'])
    if observe_rcu:
        check_rcu(data, target.get('guest_expedited', False))
    if target.get('optimization_build') in (REPORT_BUILD, *COMBINED_BUILDS):
        counts = data['checkpoint_counts']
        check(len(counts) == 4 and min(counts) >= 0 and counts[-1] == 0, 'guest report accounting drift')
    if 'free_report' in features:
        small = data.get('checkpoint_small_pages')
        check(type(small) is int and small >= 0, 'missing free fragment count')
    if 'live_report' in features:
        live = data.get('live_small_pages')
        check(type(live) is int and live >= 0, 'missing background fragment count')
    if 'standard_prefault' in target:
        standard_guest(target['standard_prefault'], data)
    if 'version_disk' in data:
        disk = data['version_disk']
        expected_discard = target['version_mode'] != 'off'
        check(disk['limit'] == (262144 if expected_discard else 0) and disk['mounts']
              and all(('discard' in m.split(',')) == expected_discard for m in disk['mounts']),
              'unexpected guest DISCARD feature or mount')
    data.update(sandbox_id=backend.sandbox_ids[sid], damon_expected=expected)
    data['isolation']['token'] = token
    if root:
        # This includes the shared prefix. Never sum across sibling branches.
        data['damon_delta_from_cold'] = _delta(root['damon_counters'], data['damon_counters'])
    return data


def standard_guest(mode, data):
    value = STANDARD_GUEST.get(mode)
    args = [word for word in data['cmdline'].split() if word.startswith('native_cache.standard_prefault=')]
    cache = data['native_cache']
    features = READ_MODES[mode][0] if mode in READ_MODES else None
    flags = [word for word in data['cmdline'].split() if word.startswith('native_cache.standard_read_opt=')]
    check(cache.get('standard_read_opt') == features and
          flags == ([] if features in (None, '0') else ['native_cache.standard_read_opt=' + features]),
          'unexpected single-page read policy')
    check((mode == 'hints' or value is not None) and cache.get('standard_prefault') == value
          and cache['demand_batch'] == 'Y'
          and args == ([] if value in (None, '0') else ['native_cache.standard_prefault=' + value]),
          'unexpected standard KVM guest mode or demand batching')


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
    def __init__(self, vms, capabilities, memory_mib, upstream, *, check_exits=False, expedited=False, vcpu=None):
        self.vms, self.capabilities = vms, capabilities
        self.memory_mib, self.upstream = memory_mib, upstream
        self.vcpu = vcpu
        self.release = UPSTREAM_KERNEL if upstream else '6.19.9-idax-asb-guest'
        self.branches, self.snapshots, self.verified = {}, {}, set()
        self.tokens = set()
        self.check_exits = check_exits
        self.expedited = expedited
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
            boot = boot_args(self.memory_mib, expedited=self.expedited)
            suffix = vm['boot_args'][len(boot):].split()
            check(vm['free_page_reporting'] is True and vm['cold'] is (kind == 'START')
                  and (self.vcpu is None or vm['vcpu'] == self.vcpu)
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
