"""Targeted multigeneration and handoff/zero-export experiments in the FC lab."""
import csv
import json
import os
from pathlib import Path
import time

from common import (ROOT, p4, save, select_task, snapshot_artifacts, capture_after,
                    observe, finish_record, processes, cleanup_wait, native_server_fds, test_outcomes)
from lifecycle import complete_chain, probe
from p1 import host_pfn
from observe import api
from control import command

MIB = 1 << 20


def disk_usage():
    """Allocated blocks, deduplicating hardlinks across the entire owned store."""
    seen = set(); groups = {}
    for name, root in [('work', p4.WORK), ('cache', p4.HOME_ROOT / 'image-cache'),
                       ('native_base', ROOT / 'runtime/native-cache')]:
        size = 0
        for path in root.rglob('*'):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                st = path.stat(); key = st.st_dev, st.st_ino
                if key not in seen:
                    size += st.st_blocks * 512; seen.add(key)
            except FileNotFoundError:
                pass
        groups[name + '_allocated_bytes'] = size
    return dict(groups, total_allocated_bytes=sum(groups.values()), unique_inodes=len(seen))


def gc_rows(output):
    path = output / 'gc.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def wait_gc(output):
    before = len(gc_rows(output)); deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        rows = gc_rows(output)
        if len(rows) >= before + 2 and all(r['collected'] == 0 for r in rows[-2:]):
            assert all(not r['retained_reasons'].get(k, 0) for r in rows[-2:]
                       for k in ('unverifiable', 'delete_failed')), rows[-2:]
            return rows[-2:]
        time.sleep(.1)
    raise RuntimeError('GC did not reach two successful idle passes')


def drain_cache(output):
    """Start each GC A/B from the same quiescent cache, outside measurement."""
    output.mkdir()
    cgroup = Path('/sys/fs/cgroup/idax-paper-predrain'); cgroup.mkdir()
    os.environ.update(IDAX_IMAGE_GC='on', IDAX_GC_TRACE=str(output / 'gc.jsonl'))
    server, log = p4.start_service('idax', output, cgroup)
    try:
        idle = wait_gc(output)
        return dict(idle_passes=idle, passes=gc_rows(output))
    finally:
        p4.stop_service(server, log, cgroup); cgroup.rmdir()


class Session:
    def __init__(self, output, round_number, gc=False, zeroed=True, handoff=True):
        self.output = output
        self.cgroup = Path('/sys/fs/cgroup') / f'idax-paper-mechanism-{round_number}'
        self.cgroup.mkdir()
        os.environ.update(IDAX_IMAGE_GC='on' if gc else 'off', IDAX_RAM_ZEROED='on' if zeroed else 'off',
                          IDAX_CAPTURE_HANDOFF='on' if handoff else 'off', IDAX_VSOCK_RECONNECT='fast',
                          IDAX_RESTORE_PREFAULT_BYTES='131072', IDAX_FORK_TIMELINE=str(output / 'fork-timeline.jsonl'),
                          IDAX_GC_TRACE=str(output / 'gc.jsonl'))
        self.server, self.log = p4.start_service('idax', output, self.cgroup)
        self.before, self.devices, self.fds = processes(), set(Path('/dev').glob('ublkb*')), native_server_fds()
        self.owned = []
        self.gc = gc
        self.record = dict(mode='idax', round=round_number, gc_enabled=gc, zeroed_enabled=zeroed,
                           handoff_enabled=handoff, actions=[], observations=[], fork_ns=[],
                           fork_intervals=[], capture_timings=[], passed=False)

    def start(self):
        started = time.monotonic_ns(); parent = p4.start(); self.owned.append(parent)
        self.record['start_ns'] = time.monotonic_ns() - started
        p4.install_trace(parent)
        state = command(parent['work'] / 'idax.sock', {'op': 'query'})
        self.base_inodes = {(b['device'], b['inode']) for b in state['state']['bindings'] if b}
        self.record['base_source_inodes'] = sorted(self.base_inodes)
        return parent

    def delete(self, instance):
        p4.cli('delete', instance['sid']); self.owned.remove(instance)

    def fork(self, parent, count, label):
        before = {r['path'] for r in snapshot_artifacts()}
        started = time.monotonic_ns()
        response = p4.http('/sandboxes/' + parent['sid'] + '/fork', {'count': count})
        ended = time.monotonic_ns()
        children = [p4.locate(r['sandbox']['sandboxID']) for r in response if r.get('sandbox')]
        self.owned.extend(children); assert len(children) == count, response
        self.record['fork_ns'].append(ended - started)
        self.record['fork_intervals'].append(dict(generation=label, start_ns=started, end_ns=ended,
            parent_work=str(parent['work']), children=[str(c['work']) for c in children]))
        capture = capture_after(self.record, before, label)
        return children, capture

    def observe(self, active, label):
        row = observe(active, self.cgroup, self.output, label)
        self.record['observations'].append(row)
        return row

    def close(self):
        for instance in self.owned[:]:
            try:
                self.delete(instance)
            except Exception as error:
                self.record.setdefault('cleanup_errors', []).append(str(error))
        self.record['disk_after_destroy'] = disk_usage()
        if self.gc:
            self.record['final_gc_idle_passes'] = wait_gc(self.output)
            self.record['final_gc_unreclaimed_candidates'] = 0
            self.record['disk_after_gc'] = disk_usage()
        self.record['gc_passes'] = gc_rows(self.output)
        self.record['cleanup'] = cleanup_wait(self.before, self.devices)
        self.record['cleanup']['new_native_server_fds'] = [r for r in native_server_fds() if r not in self.fds]
        if any(self.record['cleanup'].values()) or self.record.get('cleanup_errors'):
            self.record['passed'] = False
        p4.stop_service(self.server, self.log, self.cgroup); self.cgroup.rmdir()
        self.record['cgroup_removed'] = not self.cgroup.exists()
        if self.record.get('generation_count') and not self.gc:
            self.record['final_drain_outside_measurement'] = drain_cache(self.output / 'final-drain')
            self.record['final_gc_unreclaimed_candidates'] = 0
            self.record['disk_after_gc'] = disk_usage()
        save(self.output / 'result.json', self.record)


def write_hot(instance, generation, size=16 * MIB, rotating=False):
    value = 1 + generation * 17 % 251
    script = ('import os\n'
              f'payload=bytes([{value}])*{size}\n'
              'with open("/testbed/idax-hot.bin","wb") as f:\n'
              ' f.write(payload); f.flush(); os.fsync(f.fileno())\n')
    if rotating:
        script += (f'with open("/testbed/idax-new-{generation % 2}.bin","wb") as f:\n'
                   ' f.write(payload); f.flush(); os.fsync(f.fileno())\n')
    p4.cli('exec', instance['sid'], '--', '/usr/bin/python3', '-c', script)
    view = probe(instance['work'], '/testbed/idax-hot.bin')
    assert view['sum'] == value * size
    return bytes([value]) * size


def file_sharing(children, expected, output, label, require_dax, excluded_inodes=()):
    maps = []; paths = []
    for index, child in enumerate(children):
        started = time.monotonic_ns()
        view = probe(child['work'], '/testbed/idax-hot.bin')
        first_touch = time.monotonic_ns() - started
        assert view['sum'] == sum(expected) and len(view['pages']) * 4096 == len(expected)
        for page in view['pages']:
            assert page['head'] == list(expected[page['offset']:page['offset'] + 16])
        if require_dax:
            view = complete_chain(child['work'], '/testbed/idax-hot.bin', expected, excluded_inodes)
            view['ordinary_ram_pages'] = 0
        else:
            regions = api(child['work'], 'GET', '/vm/guest-memory-regions')
            assert len(regions) == 1
            state = command(child['work'] / 'idax.sock', {'op': 'query'})
            view['ordinary_ram_pages'] = sum(page['gpa'] < regions[0]['size'] for page in view['pages'])
            for page in view['pages']:
                if page['gpa'] < regions[0]['size']:
                    hva = regions[0]['base_host_virt_addr'] + page['gpa']
                else:
                    hva = state['hva'] + page['gpa'] - state['state']['aperture']
                page['host_pfn'] = host_pfn(child['pid'], hva)
        view['first_touch_ns'] = first_touch
        save(output / f'{label}-child-{index}.json', view)
        path = output / f'{label}-child-{index}.csv'
        with path.open('w') as stream:
            columns = ['offset', 'gpa', 'host_pfn', 'source_device', 'source_inode', 'source_offset']
            writer = csv.DictWriter(stream, fieldnames=columns, extrasaction='ignore'); writer.writeheader()
            writer.writerows(view['pages'])
        maps.append(view); paths.append(path.name)
    page_count = len(maps[0]['pages'])
    shared = sum(len({view['pages'][i]['host_pfn'] for view in maps}) == 1 for i in range(page_count))
    union = {page['host_pfn'] for view in maps for page in view['pages']}
    if require_dax:
        assert shared == page_count, ('incomplete sharing', shared, page_count)
    return dict(pages_per_child=page_count, child_count=len(children), fully_shared_pages=shared,
                file_pfn_union_bytes=len(union) * 4096, bytes_compared=True,
                ordinary_ram_pages_per_child=[v['ordinary_ram_pages'] for v in maps],
                new_source_inode_verified=require_dax and bool(excluded_inodes),
                first_touch_ns=[v['first_touch_ns'] for v in maps], evidence=paths)


def generations(output, round_number, gc):
    session = Session(output, round_number, gc=gc)
    record = session.record
    record.update(variant='gc-on' if gc else 'gc-off', generations=[], generation_count=6,
                  bytes_written_per_generation=32 * MIB, live_test_file_bytes_at_end=48 * MIB,
                  gc_scope='AgentENV image-cache hard-commit GC; native source bundles retained by live inode/FD bindings')
    try:
        record['disk_before_start'] = disk_usage()
        parent = session.start()
        for generation in range(1, 7):
            expected = write_hot(parent, generation, rotating=True)
            children, capture = session.fork(parent, 2, f'g{generation}-snapshot-fork')
            sharing = file_sharing(children, expected, output, f'g{generation}', require_dax=True,
                                   excluded_inodes=session.base_inodes)
            ready = session.observe([parent, *children], f'g{generation}-ready')
            session.delete(parent); session.delete(children[1]); parent = children[0]
            retired_at = time.monotonic()
            if gc:
                wait_gc(output)
            # Both modes get the same quiet interval for asynchronous reporting.
            # If GC needs longer, retain that measured excess instead of hiding it.
            time.sleep(max(0, 3 - (time.monotonic() - retired_at)))
            settle_seconds = time.monotonic() - retired_at
            resident = session.observe([parent], f'g{generation}-retired')
            row = dict(generation=generation, snapshot_capture_ns=capture['capture_ns'],
                       snapshot_prepare_ns=capture['prepare_ns'], snapshot_save_ns=capture['save_ns'],
                       fork_ns=record['fork_ns'][-1], sharing=sharing, disk=disk_usage(),
                       retirement_settle_seconds=settle_seconds,
                       resident_pfn_bytes=resident['physical_union_bytes'],
                       ready_pfn_bytes=ready['physical_union_bytes'], gc_pass_count=len(gc_rows(output)))
            record['generations'].append(row)
            print(json.dumps(dict(event='generation', variant=record['variant'], round=round_number, **row)), flush=True)
            save(output / 'progress.json', record)
        finish_record(record, session.cgroup)
        record['passed'] = True
    except Exception as error:
        record['error'] = repr(error)
        raise
    finally:
        session.close()
    return record


def ablation(output, round_number, variant, graph):
    session = Session(output, round_number, zeroed=variant != 'zeroed-off', handoff=variant != 'handoff-off')
    record = session.record
    record.update(variant=variant, probe_bytes=32 * MIB)
    try:
        parent = session.start()
        for name in graph['backbone'][:4]:
            record['actions'].append(p4.segment(parent, name, 'backbone'))
        expected = write_hot(parent, 1, size=32 * MIB)
        session.observe([parent], 'before-snapshot')
        before = {r['path'] for r in snapshot_artifacts()}
        started = time.monotonic_ns()
        record['snapshot'] = p4.cli('snapshot', 'create', parent['sid']).splitlines()[0].split()[-1]
        record['snapshot_ns'] = time.monotonic_ns() - started
        capture_after(record, before, 'repository-snapshot')
        children, capture = session.fork(parent, 3, 'ablation-fork')
        session.observe([parent, *children], 'fork-ready')
        record['sharing'] = file_sharing(children, expected, output, 'incremental', require_dax=variant != 'handoff-off',
                                        excluded_inodes=session.base_inodes)
        session.observe([parent, *children], 'after-first-touch')
        # Verify the entire file by direct download only after the final PFN observation.
        for index, instance in enumerate([parent, *children]):
            path = output / f'verify-{index}.bin'
            p4.cli('download', instance['sid'], '/testbed/idax-hot.bin', str(path))
            assert path.read_bytes() == expected
            branch = 'backbone' if index == 0 else f'child_{index}'
            destination = output / branch; destination.mkdir()
            p4.cli('exec', instance['sid'], '--', 'bash', '-c', 'git -C /testbed diff --binary > /run/final.diff')
            p4.cli('download', instance['sid'], '/run/final.diff', str(destination / 'patch.diff'))
            p4.cli('exec', instance['sid'], '--', 'bash', '-c', 'tar -C /run/idax-results -cf /run/results.tar backbone')
            p4.cli('download', instance['sid'], '/run/results.tar', str(destination / 'results.tar'))
        record['all_probe_bytes_equal'] = True
        finish_record(record, session.cgroup)
        record['passed'] = True
    except Exception as error:
        record['error'] = repr(error)
        raise
    finally:
        session.close()
    return record


def main(experiment):
    identity, graph = select_task('xarray-6992')
    root = ROOT / 'results/runs' / (experiment.lower() + '-' + time.strftime('%Y%m%d-%H%M%S', time.gmtime()))
    root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report = dict(phase=experiment, task='xarray-6992', identity=identity,
                  passed=False, run=str(root.relative_to(ROOT)), runs=[])
    try:
        path = root / 'warm-idax'; path.mkdir(); p4.warm('idax', path)
        for n in (1, 2):
            variants = ('gc-off', 'gc-on') if experiment == 'E3' else ('full', 'zeroed-off', 'handoff-off')
            if n == 2:
                variants = tuple(reversed(variants))
            for variant in variants:
                p4.clear_owned_snapshots()
                drain_cache(root / f'predrain-r{n}-{variant}')
                os.sync(); Path('/proc/sys/vm/drop_caches').write_text('3')
                path = root / f'r{n}-{variant}'; path.mkdir()
                print(f'PAPER_START {experiment} round={n} {variant}', flush=True)
                row = generations(path, n, variant == 'gc-on') if experiment == 'E3' else ablation(path, n, variant, graph)
                row['raw_directory'] = str(path.relative_to(ROOT))
                report['runs'].append(row)
                save(root / 'result.json', report)
                print(f'PAPER_DONE {experiment} round={n} {variant}', flush=True)
        if experiment == 'E4':
            reference = root / 'r1-full'
            expected_codes = [(a['segment'], [s['exit_code'] for s in a['actions']]) for a in report['runs'][0]['actions']]
            expected_tests = test_outcomes(reference)
            for row in report['runs']:
                actual = [(a['segment'], [s['exit_code'] for s in a['actions']]) for a in row['actions']]
                assert actual == expected_codes
                for branch in ('backbone', 'child_1', 'child_2', 'child_3'):
                    path = ROOT / row['raw_directory'] / branch / 'patch.diff'
                    assert path.read_bytes() and path.read_bytes() == (reference / branch / 'patch.diff').read_bytes()
                assert test_outcomes(ROOT / row['raw_directory']) == expected_tests
            report.update(all_branch_patches_byte_equal=True, tool_exit_codes_equal=True,
                          test_counts_equal=True, test_outcomes=expected_tests)
        report['passed'] = all(r['passed'] for r in report['runs'])
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        save(root / 'result.json', report)
        save(ROOT / 'results/p4.json', report)


if __name__ == '__main__':
    raise SystemExit('use e3.py or e4.py')
