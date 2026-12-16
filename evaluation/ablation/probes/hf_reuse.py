"""Isolated, untimed P3 reuse check against a prepared HF ZERO build.

Run as root from the repository with python3 -B -m evaluation.ablation.probes.hf_reuse.
Only the image and build are reused. No model transfers or replay events run.
"""
import argparse
import asyncio
from bisect import bisect_right
import json
from pathlib import Path
from uuid import uuid4

from IDAX_sandbox.scripts.control import command
from evaluation.ablation.run import build_targets
from evaluation.rollout.backends import IDAX, get_profile
from evaluation.rollout.events import check, load_campaign
from evaluation.rollout.matrix import campaign_workload
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.rollout.vm.dax_evidence import _work
from evaluation.rollout.vm.ram import committed_layers, ram_backing

MEMORY_MIB = 2048  # One contiguous low x86 DRAM region, so GPA == image offset.
SIZE = 32 << 20
PAGE = 4096
FILE = '/probe/work/reuse.bin'


def reused_pages(probe, ram):
    """Count only nonzero probe pages in discarded ranges actually saved as DATA."""
    check(ram['memory_size'] == MEMORY_MIB << 20 and ram['zeroed_enabled']
          and ram['zero_pages'] > 0, 'unexpected RAM size or disabled ZERO export')
    pages = probe['pages']
    check(probe['byte_compare'] and probe['bytes'] == SIZE == len(pages) * PAGE
          and len({p['gpa'] for p in pages}) == len(pages), 'incomplete reuse allocation')
    ranges = ram['ranges']
    starts = [r['image_offset'] for r in ranges]
    check(all(r['length'] > 0 and start + r['length'] <= end for r, start, end in
              zip(ranges, starts, starts[1:] + [ram['memory_size']])), 'overlapping RAM ranges')
    reused = []
    for n, page in enumerate(pages):
        address = page['gpa']
        index = bisect_right(starts, address) - 1
        check(page['offset'] == n * PAGE and address % PAGE == 0 and index >= 0
              and address + PAGE <= starts[index] + ranges[index]['length']
              and not ranges[index]['zeroed'], 'probe page omitted or marked ZERO')
        if ranges[index]['discarded']:
            reused.append(page)
    check(0 < len(reused) <= ram['skipped_zero_pages'], 'no proven reuse of a discarded page')
    return reused


async def exercise(asb, backend, workload, output, result):
    session = backend.session
    # Exercise private RAM restored from a file, as at the two post-write
    # cuts. A cold anonymous guest alone never takes the new dirty-page path.
    cold = await backend.create(dict(spec=dict(workload['spec'], memory_mib=MEMORY_MIB)))
    seed = await backend.snapshot(cold)
    await backend.delete(cold)
    parent = await backend.fork(seed)
    result.update(seed=seed, parent_backing=ram_backing(backend, parent))
    work, _ = _work(backend, parent)
    pid = backend.vm_evidence[-1]['pid']
    sock = session.short_path / work.relative_to(session.output) / 'idax-broker.sock'
    await backend.command('exec', parent, '--', 'python3', '-c',
                          f"with open('{FILE}', 'xb') as f:\n for _ in range({SIZE >> 20}): f.write(b'Z' * (1<<20))")
    source = await asb.owned_blocking(command, sock, {'op': 'probe-mmap', 'path': FILE})
    check(source['sum'] == ord('Z') * SIZE and len(source['pages']) == SIZE // PAGE,
          'incomplete file cache probe')
    # The broker warms and frees three mappings, reports free pages and fills
    # the new anonymous mapping with the P3 per-page pattern before pausing.
    asb.write_json(work / 'idax-capture-probe', {'bytes': SIZE})
    snapshot = await backend.snapshot(parent)
    result.update(parent=parent, parent_pid=pid, snapshot=snapshot,
                  layers=committed_layers(backend, parent, snapshot))
    # The managed capture directory lives only until the parent is retired.
    root = session.output / 'service'
    paths = list((root / 'firecracker-work/managed-snapshots' / parent).glob('*/mem_overlaybd/ram-export.json'))
    check(len(paths) == 1, 'expected a single private RAM export')
    ram = json.loads(paths[0].read_bytes())
    published = root / 'snapshot-store/repository/snapshots' / snapshot / 'idax/idax.json'
    capture = json.loads(published.read_bytes())
    before = capture['reuse_probe']
    asb.write_json(output / 'before.json', dict(probe=before, ram=ram, file=source, metrics=capture['metrics']))
    reused = reused_pages(before, ram)
    result.update(proven_reused_pages=len(reused), zero_pages=ram['zero_pages'],
                  skipped_zero_pages=ram['skipped_zero_pages'])
    await backend.delete(parent)
    for _ in range(100):
        if not Path('/proc', str(pid)).exists():
            break
        await asyncio.sleep(.05)
    check(not Path('/proc', str(pid)).exists(), 'parent VMM still running')
    child = await backend.fork(snapshot)
    work, _ = _work(backend, child)
    check(Path(json.loads((work / 'idax-config.json').read_bytes())['restore']).samefile(published),
          'restored a different bundle')
    result.update(child=child, ram_backing=ram_backing(backend, child))
    sock = session.short_path / work.relative_to(session.output) / 'idax-broker.sock'
    after = await asb.owned_blocking(command, sock, {'op': 'verify-reuse'})
    restored = await asb.owned_blocking(command, sock, {'op': 'probe-mmap', 'path': FILE})
    asb.write_json(output / 'after.json', dict(probe=after, reused=reused, file=restored))
    check(after['byte_compare'] and after['bytes'] == SIZE and after['pages'] == before['pages'],
          'restored allocation changed')
    # Count the subset actually traced from a former ordinary file page.
    # Other discarded pages can originate in the helper's warm allocations.
    check(restored['inode'] == source['inode'] and restored['sum'] == source['sum'],
          'file changed across handoff')
    moved = {old['gpa'] for old, new in zip(source['pages'], restored['pages'], strict=True)
             if old['offset'] == new['offset'] and old['gpa'] < ram['memory_size'] <= new['gpa']}
    check(moved and len(moved) <= capture['metrics']['installed_pages'], 'no file handoff observed')
    zeroed = {gpa for r in ram['ranges'] if r['zeroed'] and r['discarded']
              for gpa in range(r['image_offset'], r['image_offset'] + r['length'], PAGE)}
    reused_file = moved.intersection(p['gpa'] for p in reused)
    result.update(byte_compare=True, bytes=SIZE, file_pages_handed_off=len(moved),
                  reused_from_file_pages=len(reused_file), zeroed_from_file_pages=len(moved & zeroed))
    check(reused_file and moved & zeroed and reused_file.isdisjoint(zeroed),
          'expected both ZERO and reused DATA among former file pages')
    await backend.delete(child)
    await backend.delete_snapshot(snapshot)
    await backend.delete_snapshot(seed)


async def run(target_path, batch, output):
    asb = load_asb_runtime()
    meta, _ = load_campaign(batch / 'graphs/image/campaign.json')
    workload = campaign_workload(meta)
    inputs = json.loads((batch / 'inputs.json').read_bytes())
    target = build_targets(json.loads(target_path.read_bytes()), batch.name, hf=True, hf_zero=True)[IDAX]
    check(target['build_id'] == inputs['builds']['integrated']['build_id']
          and meta['network'] == 'offline' and meta['hf_input'] == dict(input='image', protocol='frozen')
          and meta['events_sha256'] == meta['source_events_sha256'] and workload['spec']['memory_mib'] == 8192,
          'wrong diagnostic build or image')
    profile = get_profile(IDAX, fair=True)
    kernel = asb.load_kernel_profile(target['kernel_profile'])
    output.mkdir(parents=True, exist_ok=False)
    runtime = Path(target['runtime_root']) / IDAX / uuid4().hex[:16]
    runtime.mkdir(parents=True)
    result = dict(status='FAIL', batch=batch.name, runtime=str(runtime), build_id=target['build_id'],
                  prepared_memory_mib=8192, diagnostic_memory_mib=MEMORY_MIB)
    with asb.writer_lock(), asb.ksm_lease(profile):
        # Validate the original 8 GiB cache key before setting the diagnostic
        # VM's smaller DAMON bound. The private service may not convert images.
        prepared = await asb.ensure_prepared_image_caches(target, profile, kernel, [workload], output)
        check(prepared['reused'] and inputs['prepared']['image'][IDAX] ==
              {key: prepared[key] for key in ('root', 'spec', 'files')}, 'different prepared cache')
        installed = dict(asb.install_cache(prepared, runtime), require_prepared=True)
        session = asb.ServiceSession(dict(target, persistent_shell=True, memory_mib=MEMORY_MIB),
                                     profile, kernel, runtime)
        backend = None
        try:
            session.start()
            backend = asb.CommandBackend(session, output)
            backend.monitor_profile = 'off'
            await asb.within_disk_reserve(exercise(asb, backend, workload, output, result),
                                          (runtime, output), 'HF reuse probe')
            asb.validate_installed(installed, runtime)
            result['status'] = 'PASS'
        except BaseException as exc:
            result['error'] = repr(exc)
            raise
        finally:
            errors = []
            if backend:
                for delete, handles in ((backend.delete, backend.live), (backend.delete_snapshot, backend.snapshots)):
                    for handle in list(handles):
                        try:
                            await delete(handle)
                        except Exception as exc:
                            errors.append(repr(exc))
            cleanup = session.close()
            cleanup.update(asb.ublk_cleanup(backend), handle_errors=errors)
            cleanup['verified'] = not any(cleanup[k] for k in
                ('processes', 'errors', 'mounts', 'ublk', 'forced_stop', 'handle_errors'))
            result['cleanup'] = cleanup
            if not cleanup['verified']:
                result['status'] = 'FAIL'
            asb.write_json(output / 'result.json', result)
            print(json.dumps(result, indent=2), flush=True)
            check(cleanup['verified'], 'diagnostic cleanup incomplete')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('target', 'batch', 'output'):
        parser.add_argument('--' + option, type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(args.target, args.batch.resolve(), args.output.resolve()))
