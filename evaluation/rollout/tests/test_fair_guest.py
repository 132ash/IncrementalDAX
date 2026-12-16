"""Exercise the fair guest checks without VMs, real guest commands or snapshots."""
import ast
import asyncio
import copy
import json
import pytest

from evaluation.ablation.analysis import guest_report
from evaluation.rollout.backends import (DROP, IDAX, STATIC, UPSTREAM, VARIANTS,
                                         a_options, ablation_policy, get_profile)
from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay import Replay
from evaluation.rollout.tests.test_guest_drop import Runtime, oracle, record_group
from evaluation.rollout.vm import damon, guest_drop


def test_fair_profile_and_locked_bounds(tmp_path):
    path = tmp_path / 'default.toml'
    path.write_text(f'[firecracker]\nboot_args="{damon.BASE} {damon.STATIC_ARGS}"\n')
    static = damon.check_upstream(path)
    assert len(static) == 11
    for backend in VARIANTS.values():
        policy = ablation_policy(backend, lower_direct=True, fair=True)
        assert VARIANTS[policy['variant']] == backend and policy['fair']
        assert a_options(policy) == dict(a_direct_io=True, a_damon=True)
        profile = get_profile(backend, fair=True)
        assert all(profile[k] is True for k in ('damon', 'free_page_reporting', 'body_direct_io',
                                               'lower_direct_io', 'upper_direct_io'))
        for memory, end in ((2048, '2147483648'), (8192, '9663676416')):
            old = damon.BASE + ' ' + get_profile(backend)['boot_args_append']
            fc = dict(boot_args=old + ' damon_reclaim.monitor_region_start=0')
            damon.configure_damon(dict(firecracker=fc), memory, backend in (UPSTREAM, DROP))
            expected = dict(static, **{'damon_reclaim.monitor_region_start': '4096',
                                       'damon_reclaim.monitor_region_end': end})
            assert damon._params(fc['boot_args']) == expected
        for setting in (dict(a_damon=False), dict(a_direct_io=False)):
            with pytest.raises(ValueError):
                get_profile(backend, fair=True, **setting)
    s, c = (get_profile(b, fair=True)['env'] for b in (STATIC, IDAX))
    assert s['IDAX_INCREMENTAL_SEAL'] == c['IDAX_INCREMENTAL_SEAL'] == 'on'
    assert s == dict(c, IDAX_INCREMENTAL_DAX='off', IDAX_CAPTURE_HANDOFF='off')
    assert c['IDAX_INCREMENTAL_DAX'] == c['IDAX_CAPTURE_HANDOFF'] == 'on'
    path.write_text(path.read_text().replace('quota_ms=20', 'quota_ms=100'))
    with pytest.raises(ValueError, match='parameters differ'):
        damon.check_upstream(path)
    path.write_text(path.read_text().replace('quota_ms=100', 'quota_ms=20 damon_reclaim.quota_ms=20'))
    with pytest.raises(ValueError, match='duplicate'):
        damon.check_upstream(path)


class FairRuntime(Runtime):
    def __init__(self, mode):
        super().__init__(backend=UPSTREAM, bpo=mode == 'bpo')
        self.session.profile = get_profile(UPSTREAM, fair=True)
        self.session.target.update(ablation_policy(UPSTREAM, fair=True))
        self.vm_evidence, self.capabilities = [], []
        self.args = damon.boot_args(8192) + ' ip=instance ' + damon.ARP_NOTIFY

    async def create(self, workload):
        sid = await super().create(workload)
        self.vm_evidence.append(dict(boot_args=self.args, memory_mib=8192,
                                     free_page_reporting=True, sandbox_id=self.sandbox_ids[sid],
                                     cold=bool(workload)))
        if workload:
            self.capabilities.append(await damon.sample_guest(self, sid, 8192))
        return sid

    async def command(self, command, *args):
        if command != 'exec':
            return await super().command(command, *args)
        sid, *_, probe = args
        compile(probe, '<guest>', 'exec')
        assignment, = [line for line in probe.splitlines() if line.startswith('root, token, cold = ')]
        root, token, cold = ast.literal_eval(assignment.split(' = ', 1)[1])
        # Each restored guest is probed only after the verifier command ran.
        assert (len(self.live[sid]) == 5) is not cold
        sample = dict(guest_kernel_release=damon.UPSTREAM_KERNEL, cmdline=self.args + ' root=/dev/vda ro',
                      damon_actual=damon._params(self.args), has_damon_reclaim=True, damon_enabled='Y',
                      kdamond_pid=42, damon_counters=dict.fromkeys(damon.COUNTERS, 0 if cold else 10),
                      isolation=dict(before='' if cold else root, after=token, inode=1234))
        sample['damon_counters']['nr_quota_exceeds'] = None
        return dict(exit_code=0, stdout=json.dumps(sample))


@pytest.mark.parametrize('mode', ['grpo', 'bpo', 'tv'])
def test_cold_and_inherited_guests(tmp_path, mode, monkeypatch):
    monkeypatch.setattr("evaluation.rollout.vm.root_io.after_seal", lambda *_: {})
    backend = FairRuntime(mode)
    path = oracle(tmp_path) if mode == 'tv' else record_group(tmp_path, bpo=backend.bpo)
    engine = Replay(backend, load_campaign(path), wait='zero', measure_rewards=True)
    result = asyncio.run(engine.run(dict(spec=dict(memory_mib=8192))))
    assert result['status'] == 'PASS' and not backend.live and not backend.snapshots
    result.update(evidence=dict(vms=backend.vm_evidence, boot_args=damon.boot_args(8192)),
                  guest_capabilities=backend.capabilities, memory_mib=8192, build_flavor='upstream',
                  guest_kernel_release=damon.UPSTREAM_KERNEL,
                  effective=dict(free_page_reporting=True, damon=True))
    damon.audit_damon(result)
    run = dict(batch='fair', variant='A', scenario=mode, sequence=1, run_id=result['run_id'],
               build_id='upstream', config_id='A', events_sha256=result['events_sha256'])
    result.update(run, guest_kernel_sha256='kernel', fair=True)
    run.update(round=1, attempt=1, receipt='result.json')
    rows = list(guest_report._guests(run, result))
    assert sum(r['phase'] == 'cold' for r in rows) == (4 if mode == 'grpo' else 1)
    assert sum(r['phase'] == 'final' for r in rows) == 4
    assert sum(r['restored'] for r in rows) == (0 if mode == 'grpo' else 3)
    for row in rows:
        assert row['expected.damon_reclaim.monitor_region_end'] == '9663676416'
        assert row['actual.page_reporting.page_reporting_order'] == '6'
        assert row['nr_quota_exceeds'] == 'unobserved'
        assert row['delta_from_cold.bytes_reclaimed_regions'] == (None if row['phase'] == 'cold' else 10)
    with pytest.raises(ValueError, match='changed after audit'):
        list(guest_report._guests(run, dict(result, run_id='other')))
    index = next(i for i, row in reversed(list(enumerate(result['events']))) if row['kind'] == 'VERIFY')
    sample = result['events'][index]['guest_capabilities']
    assert sample['damon_delta_from_cold']['nr_quota_exceeds'] is None
    assert sample['damon_delta_from_cold']['bytes_reclaimed_regions'] == 10
    for key, value in (('cmdline', sample['cmdline'] + ' damon_reclaim.enabled=Y'),
                       ('kdamond_pid', 0), ('damon_actual', {}), ('damon_expected', {}),
                       ('damon_delta_from_cold', {}), ('guest_kernel_release', '6.1.175'),
                       ('isolation', dict(sample['isolation'], before='different'))):
        bad = copy.deepcopy(result)
        bad['events'][index]['guest_capabilities'][key] = value
        with pytest.raises(ValueError):
            damon.audit_damon(bad)
    result['evidence']['vms'][-1]['free_page_reporting'] = False
    with pytest.raises(ValueError, match='free page reporting'):
        damon.audit_damon(result)


def test_nested_parent_guests_share_one_ram_device_per_save(tmp_path, monkeypatch):
    from evaluation.rollout.dag_report import coverage
    from evaluation.rollout.replay import physical_events
    from evaluation.rollout.tests.test_fair_storage_report import io_record
    from evaluation.rollout.vm.root_io import audit_root_io

    class Restores(FairRuntime):
        def __init__(self):
            super().__init__('tv')
            self.gates = {}

        async def create(self, workload):
            sid = await super().create(workload)
            n = len(self.vm_evidence)
            self.vm_evidence[-1].update(pid=n, diskseq=n, device=f'/dev/ublkb{n}',
                                        **io_record(10, [2, n], [[2, 101]]))
            if workload:
                self.lifecycle.append(dict(operation='start', sandbox_id=self.sandbox_ids[sid]))
            return sid

        async def fork(self, snapshot):
            await self.gates.setdefault(snapshot, asyncio.Barrier(2)).wait()
            sid = await super().fork(snapshot)
            self.lifecycle.append(dict(operation='fork', sandbox_id=self.sandbox_ids[sid],
                                       snapshot_id=snapshot, executable_ready_ns=1))
            return sid

        def root_io(self, sid):
            return dict(diskseq=self.sandbox_ids[sid], read_sectors=1, write_sectors=2)

    def mapping(backend, sid):
        n = list(backend.gates).index(backend.live[sid]) + 20
        return dict(path=f'/dev/ublkb{n}', device=1, inode=n, rdev=n, diskseq=n,
                    mapped_bytes=8192 << 20, pid=len(backend.vm_evidence))

    monkeypatch.setattr('evaluation.rollout.vm.ram.ram_backing', mapping)
    monkeypatch.setattr('evaluation.rollout.vm.ram.committed_layers',
                        lambda *_: [dict(digest='sha256:' + 'a'*64, size=8192)])
    monkeypatch.setattr('evaluation.rollout.vm.root_io.after_seal', lambda *_: io_record(10, [2, 90], [[2, 101]]))
    backend = Restores()
    meta, events = load_campaign(oracle(tmp_path))
    meta.update(hf_input=dict(input='image', protocol='frozen'), source_events_sha256=meta['events_sha256'])
    engine = Replay(backend, (meta, events), wait='zero', measure_rewards=True, parent_policy='restore')
    result = asyncio.run(engine.run(dict(spec=dict(memory_mib=8192))))
    daemon = dict(pid=10, root_io_engine=2, upper_direct_io=True,
                  root_config='/runtime/service/overlaybd/overlaybd-global.json')
    result.update(evidence=dict(vms=backend.vm_evidence, boot_args=damon.boot_args(8192),
                                services={'uvm-ublk-daemon': daemon}),
                  guest_capabilities=backend.capabilities, memory_mib=8192, build_flavor='upstream',
                  backend_profile=backend.session.profile, runtime='/runtime',
                  guest_kernel_release=damon.UPSTREAM_KERNEL, lifecycle=backend.lifecycle, think_time='zero',
                  effective=dict(free_page_reporting=True, damon=True))
    assert result['status'] == 'PASS' and not backend.live and not backend.snapshots
    assert len(backend.vm_evidence) == 7 and len(backend.capabilities) == 1
    assert sum('root_io_before' in r and 'root_io_after' in r for r in result['events']) == 6
    counts = coverage(result, meta)
    assert counts['physical_restores'] == 6 and counts['forks'] == 3
    damon.audit_damon(result)
    audit_root_io(result, require_ram=True)
    expanded = physical_events(result['events'])
    save = next(e for e in expanded if e['kind'] == 'SNAPSHOT')
    first, second = [e for e in expanded if e['kind'] == 'FORK' and e['snapshot_id'] == save['snapshot_id']]
    first['ram_backing']['diskseq'] += 1
    with pytest.raises(ValueError, match='different RAM backings'):
        audit_root_io(result)
    first['ram_backing']['diskseq'] -= 1
    vms = {v['sandbox_id']: v for v in backend.vm_evidence}
    first_ino = vms[first['sandbox_id']]['root_sources'][0]['inode']
    vms[second['sandbox_id']].update(io_record(10, [2, first_ino], [[2, 101]]))
    with pytest.raises(ValueError, match='shared writable root'):
        audit_root_io(result)


def test_fair_drop_rejects_previous_kernel():
    compile(guest_drop.FAIR_PROGRAM, '<guest>', 'exec')
    assert damon.UPSTREAM_KERNEL in guest_drop.FAIR_PROGRAM
    with pytest.raises(ValueError, match='invalid guest identity'):
        guest_drop._validate_samples(dict(kernel='6.1.175'), fair=True)
    with pytest.raises(ValueError, match='invalid guest identity'):
        guest_drop._validate_samples(dict(kernel=damon.UPSTREAM_KERNEL))


def test_guest_export_requires_complete_batch(tmp_path):
    with pytest.raises(ValueError, match='incomplete'):
        guest_report.damon_rows(tmp_path, [])
