"""One independent AgentENV exec per A-drop checkpoint. Never run the payload locally."""
import asyncio
import json
from pathlib import Path
import time
import tomllib
import uuid

from ..backends import DROP, ablation_policy
from .damon import UPSTREAM_KERNEL
from .transport import _service_port


FIELDS = ('Cached', 'Dirty', 'Writeback', 'Shmem', 'Mapped')
POINTS = ('before_sync', 'after_sync', 'after_drop')
OWNER_FIELDS = ('run_id', 'event_id', 'group_id', 'branch_id', 'turn_id', 'checkpoint_id', 'sandbox_id')

# A Firecracker microVM need not expose SMBIOS/DMI. Bind the VMM through its
# MMDS and executable on the host, then check the guest boot and procfs here.
_PROGRAM = r'''
import json, os, sys, time, uuid
from pathlib import Path
proc = Path('/proc')
host = str(uuid.UUID(sys.argv[1]))
kernel = os.uname().release
args = (proc/'cmdline').read_text().split()
if (os.geteuid() != 0 or not (%s) or
        not {'init=/init', 'pci=off', 'damon_reclaim.enabled=Y'}.issubset(args) or
        (proc/'asb_pagecache').exists()):
    raise RuntimeError('expected the upstream AgentENV guest as root')
mounts = (proc/'self/mountinfo').read_text().splitlines()
if not any(row.split()[4] == '/proc' and ' - proc ' in row for row in mounts):
    raise RuntimeError('missing guest procfs')
target = proc/'sys/vm/drop_caches'
if target.stat().st_dev != proc.stat().st_dev or not os.access(target, os.W_OK):
    raise RuntimeError('guest cache control unavailable')

def sample():
    boot = str(uuid.UUID((proc/'sys/kernel/random/boot_id').read_text().strip()))
    if boot == host:
        raise RuntimeError('guest boot identity matches host')
    mem = {}
    for line in (proc/'meminfo').read_text().splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] == 'kB':
            mem[parts[0].rstrip(':')] = int(parts[1])
    vm = {k: int(v) for k, v in map(str.split, (proc/'vmstat').read_text().splitlines())}
    return dict(boot_id=boot, meminfo_kib={k: mem[k] for k in %r},
                drop_pagecache=vm.get('drop_pagecache'), pgpgin=vm['pgpgin'], pgpgout=vm['pgpgout'])

before = sample()
start = time.monotonic_ns()
os.sync()
sync_ns = time.monotonic_ns() - start
synced = sample()
if synced['boot_id'] != before['boot_id']:
    raise RuntimeError('guest changed during sync')
start = time.monotonic_ns()
fd = os.open(target, os.O_WRONLY | os.O_NOFOLLOW)
try:
    written = os.write(fd, b'1\n')
    if written != 2:
        raise RuntimeError('short guest cache control write')
finally:
    os.close(fd)
drop_ns = time.monotonic_ns() - start
after = sample()
print(json.dumps(dict(kernel=kernel, euid=os.geteuid(), procfs=True, written=written,
                      before_sync=before, after_sync=synced, after_drop=after,
                      sync_ns=sync_ns, drop_ns=drop_ns)))
'''
PROGRAM = _PROGRAM % ("kernel.startswith('6.1.175')", FIELDS)
FAIR_PROGRAM = _PROGRAM % ('kernel == ' + repr(UPSTREAM_KERNEL), FIELDS)


def _require(condition, message):
    if not condition:
        raise ValueError('A-drop: ' + message)


def _owned(session, sid):
    """Check the actual aenv endpoint and live Firecracker MMDS instance ID."""
    fair = session.profile.get('fair', False)
    _require(session.purpose == 'eval' and session.profile['name'] == DROP
             and session.profile['build_flavor'] == 'upstream' and session.target['backend'] == DROP
             and session.target.get('fair', False) is fair
             and all(session.target.get(k) == v for k, v in ablation_policy(DROP, fair=fair).items()),
             'wrong service or policy')
    _require(str(uuid.UUID(sid)) == sid, 'invalid sandbox ID')
    files = session.target['artifacts']
    pid = session.process.pid
    _require(session.process.poll() is None and session.binding.owned(pid)
             and session.executables['server']['pid'] == pid
             and Path('/proc', str(pid), 'exe').samefile(files['server']),
             'unowned AgentENV service')
    creds = Path(session.env['XDG_CONFIG_HOME']) / 'aenv/credentials'
    _require(creds == session.credentials and creds.resolve(strict=True) == session.output/'credentials/aenv/credentials'
             and session.url == 'http://127.0.0.1:' + str(_service_port(session.url))
             and tomllib.loads(creds.read_text()) == dict(url=session.url, api_key=session.env['AENV_API_KEY']),
             'wrong CLI endpoint')
    vm = session.binding.resolve(sid)
    host = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    _require(vm['boot_id'] == host == session.process_identity['boot_id']
             and session.binding.owned(vm['pid'])
             and Path('/proc', str(vm['pid']), 'exe').samefile(files['firecracker']),
             'wrong VMM identity')
    return dict(host_boot_id=host, service_pid=pid, firecracker_pid=vm['pid'])


def _number(value):
    return type(value) is int and value >= 0


def _validate_samples(drop, *, fair=False):
    expected_kernel = drop['kernel'] == UPSTREAM_KERNEL if fair else drop['kernel'].startswith('6.1.175')
    _require(expected_kernel and drop['procfs'] is True and drop['written'] == 2
             and _number(drop['euid']) and drop['euid'] == 0, 'invalid guest identity or write')
    host = uuid.UUID(drop['host_boot_id'])
    boots = {uuid.UUID(drop[k]['boot_id']) for k in POINTS}
    _require(len(boots) == 1 and host not in boots, 'wrong guest boot ID')
    for point in POINTS:
        sample = drop[point]
        _require(all(_number(sample['meminfo_kib'][key]) for key in FIELDS)
                 and _number(sample['pgpgin']) and _number(sample['pgpgout']), 'bad guest counters')
    counts = [drop[k]['drop_pagecache'] for k in POINTS]
    _require(counts == [None] * 3 or (all(map(_number, counts))
             and counts[0] == counts[1] == counts[2] - 1), 'wrong drop_pagecache delta')
    _require(all(_number(drop[k]) for k in ('sync_ns', 'drop_ns', 'rpc_ns', 'rpc_start_ns', 'rpc_return_ns'))
             and drop['rpc_return_ns'] - drop['rpc_start_ns'] == drop['rpc_ns']
             and drop['rpc_ns'] >= drop['sync_ns'] + drop['drop_ns'], 'invalid RPC interval')
    residual = drop['after_drop']['meminfo_kib']['Cached']
    return dict(cached_reduction_kib=drop['after_sync']['meminfo_kib']['Cached'] - residual,
                cached_residual_kib=residual)


async def drop_guest(runtime, sid, row):
    """Record even an interrupted attempt. A malformed or failed exec is never retried."""
    drop = row['guest_drop'] = {k: row[k] for k in OWNER_FIELDS}
    drop.update(status='FAIL', policy='sync-drop-1')
    drop.update(await asyncio.to_thread(_owned, runtime.session, sid))
    fair = runtime.session.profile.get('fair', False)
    drop['rpc_start_ns'] = time.monotonic_ns()
    try:
        result = await runtime.command('exec', sid, '--', 'python3', '-I', '-B', '-S', '-c',
                                       FAIR_PROGRAM if fair else PROGRAM, drop['host_boot_id'])
    finally:
        drop['rpc_return_ns'] = time.monotonic_ns()
        drop['rpc_ns'] = drop['rpc_return_ns'] - drop['rpc_start_ns']
    _require(result['exit_code'] == 0, 'guest control failed')
    value = json.loads(result['stdout'])
    # Guest output must never override the host's timing or ownership fields.
    for key in (*POINTS, 'kernel', 'euid', 'procfs', 'written', 'sync_ns', 'drop_ns'):
        drop[key] = value[key]
    drop.update(_validate_samples(drop, fair=fair))
    return drop


def validate_drop(row, *, fair=False):
    """Recompute the signed reduction and check the event association and host timings."""
    try:
        drop = row['guest_drop']
        _require(row['kind'] == 'SNAPSHOT' and drop['policy'] == 'sync-drop-1'
                 and drop['status'] == 'PASS' and all(row[k] == drop[k] for k in (*OWNER_FIELDS, 'snapshot_id')),
                 'unconfirmed control or mismatched checkpoint')
        _require(all(drop[k] == v for k, v in _validate_samples(drop, fair=fair).items()), 'bad cached values')
        _require(all(_number(drop[k]) and drop[k] > 0 for k in ('service_pid', 'firecracker_pid'))
                 and _number(drop['gap_ns']) and _number(row['create_ns'])
                 and row['create_start_ns'] - drop['rpc_return_ns'] == drop['gap_ns']
                 and row['elapsed_ns'] >= drop['rpc_ns'] + drop['gap_ns'] + row['create_ns'],
                 'bad ownership or create interval')
    except (KeyError, AttributeError, TypeError) as exc:
        raise ValueError('A-drop: incomplete control receipt') from exc
