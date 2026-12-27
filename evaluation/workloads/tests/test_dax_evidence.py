"""Exercise the on-disk bundle audit and its post-release replay on temporary inodes."""
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import pytest

from evaluation.workloads.runner.backends import IDAX, STATIC, UPSTREAM
from evaluation.workloads.runner.vm.dax_evidence import _collect, validate_dax


def write(path, value):
    path.write_text(json.dumps(value))


def upper(directory, writable=False):
    directory.mkdir(parents=True, exist_ok=True)
    result = {}
    for key in ('data', 'index'):
        path = directory / ('upper.' + key)
        path.write_bytes(key.encode())
        path.chmod(0o644 if writable else 0o444)
        result[key] = str(path)
    return result


def identity(path):
    info = Path(path).stat()
    return [info.st_dev, info.st_ino]


def copied(source, target):
    return dict(elapsed_ns=7, **{
        key: {'bytes': len(key), 'from': identity(value), 'to': identity(target[key])}
        for key, value in source.items()})


def graph(tmp_path, backend, fanout, *, fair=False):
    static = backend == STATIC and not fair
    snapshot = str(uuid4())
    repository = tmp_path / 'service/snapshot-store/repository/snapshots' / snapshot / 'idax'
    repository.mkdir(parents=True)
    parent = tmp_path / 'parent'
    live = upper(parent / 'native', True)
    saved = upper(repository) if static else {}
    tx = str(uuid4())
    sources = []
    for i in range(1 if static else 2):
        path = repository / f'source-{i}'
        path.write_bytes(b'0' * 2048)
        path.chmod(0o444)
        sources.append(dict(path=str(path), bytes=2048))
    metrics = dict(incremental_seal=not static, handoff_enabled=not static, installed_pages=0 if static else 3,
                   native_checkpoint_ns=8, handoff_ns=19)
    if static:
        staged = upper(tmp_path / 'stage')
        copies = dict(capture=copied(live, staged), publish=copied(staged, saved))
        seal = dict(private_upper_flushed=True)
    else:
        copies = {}
        seal = dict(seal_ns=42, block_index=dict(generation=2, sources=2))

    def bundle(work, directory, active, immutable, stats):
        directory.mkdir(parents=True, exist_ok=True)
        metadata = dict(version=1, tx=tx, image=str(directory / 'image.json'), root=str(directory / 'root.json'),
                        metrics=metrics, sealed=seal)
        if static:
            metadata.update(private_upper=immutable, upper_copies=stats)
        root = dict(version=1, generation=2, sources=[], source_sectors=[2] * len(sources))
        for i, source in enumerate(sources):
            path = directory / f'source-{i}'
            if directory != repository:
                path.hardlink_to(source['path'])
            root['sources'].append(dict(source, path=str(path)))
        if fair:
            node = directory / 'index.nodes'
            if directory == repository:
                node.write_bytes(b'x' * 2048)
                node.chmod(0o444)
            else:
                node.hardlink_to(repository / 'index.nodes')
            root['nodes'] = [dict(path=str(node), bytes=2048)]
            bindings, resources = [], []
            for i, source in enumerate(root['sources'] + root['nodes']):
                device, inode = identity(source['path'])
                bindings.append(dict(path=source['path'], index=i, generation=1, offset=i * 2048,
                                     length=2048, device=device, inode=inode, file_size=2048, file_offset=0))
                resource = dict(kind=0, slot=i, binding=i, generation=1, offset=i * 2048, length=2048)
                if i == len(root['sources']):
                    resource.update(kind=1, slot=0)
                elif i and backend == STATIC:
                    resource.update(kind=2, binding=0, generation=0, offset=0, length=0)
                resources.append(resource)
            metadata['bindings'] = bindings
            ack = dict(tx=tx, ok=True, frozen=True)
            write(work / 'idax-root-ack.json', dict(
                status=dict(tx=tx, frozen=True, valid=False, root_generation=2), restore=ack,
                thaw=dict(ok=True, frozen=False)))
            previous = dict(data=dict(identity=identity(root['sources'][1]['path']), bytes=1024),
                            index=dict(identity=[987, 321], bytes=512))
            if backend != IDAX:
                metrics.update(base_installed_pages=0, incremental_installed_pages=0,
                               ranges_calls=0, range_rows=0, handoff_calls=0, prepare_source_calls=0)
            metrics.update(handoff_enabled=backend == IDAX, installed_pages=0,
                           previous_upper=previous, sealed_bytes=2048,
                           native_before_freeze=dict(write_bytes=1024), native_after_freeze=dict(write_bytes=1536),
                           guest_root=dict(ack=ack, incremental_dax=backend != STATIC,
                                           base_identity=identity(sources[0]['path']),
                                           generation=2, resources=resources))
            seal.update(payload_copy_bytes=0, generation=2)
            seal['block_index'].update(node_files=1, build=dict(written_bytes=4096, payload_copy_bytes=0))
        write(directory / 'idax.json', metadata)
        write(directory / 'image.json', dict(nativeIndex=metadata['root'], upper=immutable))
        write(directory / 'root.json', root)
        write(work / 'native/image.json', dict(nativeIndex=metadata['root'], upper=active))

    bundle(parent, repository, live, saved, copies)
    common = dict(checkpoint_id='c1', snapshot_id=snapshot)
    snapshot_data = _collect(tmp_path, parent, 'native-serve-hybrid', snapshot, 'SNAPSHOT', fair=fair)
    yield dict(common, kind='SNAPSHOT', sandbox_id='parent', dax=snapshot_data)
    for child in range(fanout):
        work = tmp_path / f'child-{child}'
        destination = work / 'idax-restored'
        restored = upper(work / 'native', True)
        clone = upper(destination) if static else {}
        stats = dict(copies, clone=copied(saved, clone)) if static else {}
        bundle(work, destination, restored, clone, stats)
        write(work / 'idax-config.json', dict(restore=str(repository / 'idax.json')))
        if static:
            write(work / 'idax-upper-restore.json', copied(clone, restored))
        data = _collect(tmp_path, work, 'native-serve' if static else 'native-serve-hybrid', snapshot,
                        'FORK', fair=fair)
        yield dict(common, kind='FORK', sandbox_id=work.name, dax=data)


def test_three_private_restores_and_tampered_receipts(tmp_path):
    events = list(graph(tmp_path, STATIC, 3))
    assert validate_dax(events, STATIC) == dict(installed_pages=0, new_sources=0, new_source_live_bytes=0,
                                                snapshot_copy_bytes=18, snapshot_copy_ns=14,
                                                fork_copy_bytes=54, fork_copy_ns=42)
    altered = deepcopy(events)
    first, second = [r['dax'] for r in altered[1:3]]
    second['active']['index'] = first['active']['index']
    second['copies']['restore']['index']['to'] = first['active']['index']['identity']
    with pytest.raises(ValueError, match='shared across VMs'):
        validate_dax(altered, STATIC)
    for field, bad in [('bytes', 0), ('from', [0, 1]), ('to', [0, 2])]:
        altered = deepcopy(events)
        altered[1]['dax']['copies']['restore']['data'][field] = bad
        with pytest.raises(ValueError, match='copy chain'):
            validate_dax(altered, STATIC)
    with pytest.raises(ValueError, match='unexpected DAX'):
        validate_dax(events, UPSTREAM)
    with pytest.raises(ValueError, match='invalid DAX'):
        validate_dax(events, IDAX)


def test_incremental_restore_and_zero_installs(tmp_path):
    events = list(graph(tmp_path, IDAX, 1))
    assert validate_dax(events, IDAX) == dict(installed_pages=3, new_sources=1, new_source_live_bytes=1024,
                                             snapshot_copy_bytes=0, snapshot_copy_ns=0,
                                             fork_copy_bytes=0, fork_copy_ns=0)
    for row in events:
        row['dax']['capture']['installed_pages'] = 0
    assert validate_dax(events, IDAX)['installed_pages'] == 0
    events[1]['dax']['command'] = 'native-serve'
    with pytest.raises(ValueError, match='wrong DAX restore'):
        validate_dax(events, IDAX)


def test_static_rejects_extra_source_and_mismatched_tx(tmp_path):
    events = list(graph(tmp_path, STATIC, 1))
    events[1]['dax']['capture']['tx'] = str(uuid4())
    with pytest.raises(ValueError, match='does not match parent'):
        validate_dax(events, STATIC)
    events[0]['dax']['capture']['sources'].append(dict(identity=[7, 123], slot=1, bytes=2000, live_bytes=512))
    with pytest.raises(ValueError, match='invalid static'):
        validate_dax(events, STATIC)


@pytest.mark.parametrize('backend', [STATIC, IDAX])
def test_shared_seal_inodes_and_exact_guest_mapping(tmp_path, backend):
    events = list(graph(tmp_path, backend, 3, fair=True))
    totals = validate_dax(events, backend, fair=True)
    assert totals == dict(new_source_live_bytes=1024, new_sources=1, installed_pages=0,
                          snapshot_copy_bytes=0, fork_copy_bytes=0, snapshot_copy_ns=0, fork_copy_ns=0,
                          freeze_write_bytes=512, index_write_bytes=4096,
                          compact_copy_bytes=0, compact_read_bytes=0)
    for path, value, message in [
            (('capture', 'guest_root', 'resources', 1, 'kind'), 0 if backend == STATIC else 2, 'mapping'),
            (('capture', 'guest_root', 'resources', 0, 'slot'), 5, 'mapping'),
            (('capture', 'guest_root', 'resources', 2, 'kind'), 2, 'mapping'),
            (('capture', 'bindings', 0, 'generation'), 9, 'mapping'),
            (('capture', 'guest_root', 'base_identity'), [1, 2], 'base identity'),
            (('guest_ack', 'status', 'root_generation'), 1, 'commit or thaw'),
            (('capture', 'guest_root', 'ack', 'ok'), False, 'commit or thaw'),
            (('capture', 'payload_copy_bytes'), 4096, 'payload copy'),
            (('active', 'index'), events[2]['dax']['active']['index'], 'shared across VMs')]:
        changed = deepcopy(events)
        obj = changed[1]['dax']
        for key in path[:-1]:
            obj = obj[key]
        obj[path[-1]] = value
        with pytest.raises(ValueError, match=message):
            validate_dax(changed, backend, fair=True)
    for event in events:
        event['dax']['capture']['installed_pages'] = 17
    if backend == STATIC:
        with pytest.raises(ValueError, match='handoff'):
            validate_dax(events, backend, fair=True)
    else:
        assert validate_dax(events, backend, fair=True)['installed_pages'] == 17


def test_compaction_does_not_count_as_private_copy(tmp_path):
    events = list(graph(tmp_path, STATIC, 1, fair=True))
    for event in events:
        meta = event['dax']['capture']
        meta.update(sealed_generation=1, compaction=dict(copied_bytes=8192, read_bytes=4096,
                                                          sources_after=2, plan=dict(selected=[3])))
        meta['block_index']['build']['payload_copy_bytes'] = 8192
    totals = validate_dax(events, STATIC, fair=True)
    assert totals['compact_read_bytes'] == 4096 and totals['compact_copy_bytes'] == 8192
    assert totals['snapshot_copy_bytes'] == 0
    events[0]['dax']['capture']['compaction']['plan']['selected'] = [0]
    with pytest.raises(ValueError, match='compaction'):
        validate_dax(events, STATIC, fair=True)


@pytest.mark.parametrize("arm", ["S", "M"])
def test_mapping_without_active_install(tmp_path, arm):
    from evaluation.workloads.runner.backends import BRANCH_VARIANTS, get_profile

    backend = BRANCH_VARIANTS[arm]
    profile = get_profile(backend, fair=True)
    assert profile['env']['IDAX_INCREMENTAL_DAX'] == ('on' if arm == 'M' else 'off')
    assert profile['env']['IDAX_CAPTURE_HANDOFF'] == 'off'
    events = list(graph(tmp_path, backend, 2, fair=True))
    assert validate_dax(events, backend, fair=True)['installed_pages'] == 0
    for change in ('root', 'rpc', 'switch', 'install', 'threshold'):
        altered = deepcopy(events)
        capture = altered[0]['dax']['capture']
        if change == 'root':
            capture['guest_root']['incremental_dax'] = arm != 'M'
        elif change == 'rpc':
            capture['stages']['ranges_calls'] = 1
        elif change == 'switch':
            capture['handoff_enabled'] = not capture['handoff_enabled']
        elif change == 'install':
            capture.update(installed_pages=1, incremental_installed_pages=1)
        else:
            capture['handoff_min_bytes'] = 1
        with pytest.raises(ValueError):
            validate_dax(altered, backend, fair=True)


def test_metadata_aliases(tmp_path):
    """A leaf symlink may not move a sealed source to another directory."""
    from evaluation.workloads.runner.vm.dax_evidence import _file, _sources
    src = tmp_path / "src"
    src.mkdir()
    body = src / "data"
    body.write_bytes(b"sample")
    body.chmod(0o444)
    alias = src / "alias"
    alias.symlink_to(body)
    root = {"sources": [{"path": str(alias), "bytes": 6}], "source_sectors": [1]}
    assert _sources(root)[0]["identity"] == identity(body)
    with pytest.raises(ValueError, match="location or permissions"):
        _file(alias, src, True)
    outside = tmp_path / "other"
    body.rename(outside)
    alias.unlink()
    alias.symlink_to(outside)
    with pytest.raises(ValueError, match="location or permissions"):
        _sources(root)
    with pytest.raises(FileNotFoundError):
        _file(body, src, False)
