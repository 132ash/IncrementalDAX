"""Use small disposable files only. Never enter the real experiment writer lock."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.branching.setup import cache_archive as archive


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    batch, volume = tmp_path / 'b16', tmp_path / 'data'
    monkeypatch.setattr(archive, 'BATCH', batch)
    monkeypatch.setattr(archive, 'VOLUME', volume)
    monkeypatch.setattr(archive, 'RESERVE', 0)
    calls = []

    @contextmanager
    def lock():
        calls.append('enter')
        try:
            yield
        finally:
            calls.append('leave')

    monkeypatch.setattr(archive, 'load_asb_runtime', lambda: SimpleNamespace(writer_lock=lock))
    entries, originals, receipts = {}, {}, []
    data = bytes(range(256)) * 4096
    digest = sha256(data).hexdigest()
    layer = Path('service/image-cache/commits') / ('sha256-' + digest) / 'overlaybd.commit'
    backend = 'agentenv-upstream'
    for i, task in enumerate(sorted(archive.TASKS)):
        root = volume / 'prepared-caches' / backend / f'{i:016x}-0123456789ab'
        runtime = volume / 'runtime' / backend / f'{i:016x}'
        master = root / layer
        write(master, data)
        for child in (runtime / layer, runtime / archive.LAYERS / ('sha256_' + digest + '.overlaybd.commit')):
            child.parent.mkdir(parents=True, exist_ok=True)
            os.link(master, child)
        small, metadata = root / 'small', root / 'metadata'
        write(small, b'a')
        write(metadata, data)
        files = []
        for p in (master, small, metadata):
            s = p.stat()
            files.append(dict(path=str(p.relative_to(root)), device=s.st_dev, inode=s.st_ino, size=s.st_size,
                              mtime_ns=s.st_mtime_ns, metadata=p == metadata))
        entries[task] = {backend: dict(root=str(root), files=files)}
        receipt = batch / 'sampling' / task / 'a/measurement/result.json'
        write(receipt, json.dumps(dict(runtime=str(runtime), prepared_cache_root=str(root), backend=backend,
                                       service_cleanup=dict(verified=True))).encode())
        receipts.append(receipt)
    duckdb = volume / 'prepared-caches' / backend / 'duckdb' / layer
    write(duckdb, data)
    write(batch / 'sampling/duckdb__duckdb-23413/a/measurement/result.json', b'unreadable')
    manifest = dict(prepared=entries)
    write(batch / 'inputs.json', archive.canonical(manifest))
    monkeypatch.setattr(archive, 'INPUTS', archive.identity(manifest))
    for p in volume.rglob('*'):
        if p.is_file():
            s = p.stat()
            originals[p] = (s.st_ino, s.st_nlink, s.st_mtime_ns, s.st_mode, sha256(p.read_bytes()).digest())
    return SimpleNamespace(batch=batch, volume=volume, folder=batch/'cache-archive', originals=originals,
                           calls=calls, receipts=receipts, master=master, duckdb=duckdb, digest=digest)


def intact(cache):
    assert {p for p in cache.volume.rglob('*') if p.is_file()} == cache.originals.keys()
    for p, expected in cache.originals.items():
        s = p.stat()
        assert (s.st_ino, s.st_nlink, s.st_mtime_ns, s.st_mode, sha256(p.read_bytes()).digest()) == expected


def test_lifecycle_preserves_inodes_links_and_unrelated_files(cache):
    assert archive.execute('pack') == dict(action='pack', files=2, links=6, bytes=2 << 20, unique_blobs=1)
    assert len(list(cache.folder.glob('*.zst'))) == 1
    intact(cache)
    archive.execute('pack')
    archive.execute('park')
    archive.execute('park')
    for path, (inode, links, *_) in cache.originals.items():
        if links == 3:
            hidden = archive._hidden(path)
            assert not path.exists() and hidden.stat().st_ino == inode and hidden.stat().st_size == 0
        else:
            assert path.stat().st_ino == inode and not archive._hidden(path).exists()
    archive.execute('restore')
    archive.execute('restore')
    assert cache.calls == ['enter', 'leave'] * 6
    intact(cache)


@pytest.mark.parametrize('damage', ['external', 'ram', 'cleanup', 'redirected', 'collision', 'manifest', 'corrupt'])
def test_rejects_entire_park_before_touching_any_file(cache, damage):
    archive.execute('pack')
    if damage == 'external':
        os.link(cache.master, cache.batch / 'unexpected')
    elif damage in ('ram', 'cleanup'):
        path = cache.receipts[-1]
        r = json.loads(path.read_bytes())
        r.update(events=[dict(ram_layers=[dict(digest='sha256:' + cache.digest)])] if damage == 'ram' else [],
                 service_cleanup=dict(verified=damage != 'cleanup'))
        path.write_text(json.dumps(r))
    elif damage == 'redirected':
        archive._hidden(cache.master).symlink_to(cache.duckdb)
    elif damage == 'collision':
        archive._hidden(cache.master).write_bytes(b'other')
    elif damage == 'manifest':
        path = cache.folder / 'manifest.json'
        r = json.loads(path.read_bytes())
        r['files'][-1]['paths'][0] = str(cache.duckdb)
        r['digest'] = archive.identity(r['files'])
        path.write_text(json.dumps(r))
    else:
        (cache.folder / (cache.digest + '.zst')).write_bytes(b'corrupt')
    with pytest.raises(ValueError):
        archive.execute('park')
    assert all(p.exists() and sha256(p.read_bytes()).digest() == old[-1] for p, old in cache.originals.items())
    assert cache.calls == ['enter', 'leave'] * 2


def test_reserve_failure_never_publishes_partial_backup_or_restores(cache, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(archive, 'RESERVE', 1 << 62)
        with pytest.raises(ValueError, match='reserve'):
            archive.execute('pack')
    assert not (cache.folder / 'manifest.json').exists()
    intact(cache)
    archive.execute('pack')
    archive.execute('park')
    with monkeypatch.context() as m:
        m.setattr(archive, 'RESERVE', 1 << 62)
        with pytest.raises(ValueError, match='reserve'):
            archive.execute('restore')
    assert archive._hidden(cache.master).stat().st_size == 0
    archive.execute('restore')
    intact(cache)


@pytest.mark.parametrize('step', ['park', 'restore'])
def test_restore_after_interrupted_alias_rename(cache, step, monkeypatch):
    archive.execute('pack')
    if step == 'restore':
        archive.execute('park')
    original = archive._rename

    def stop(src, dest):
        original(src, dest)
        raise InterruptedError

    with monkeypatch.context() as m:
        m.setattr(archive, '_rename', stop)
        with pytest.raises(InterruptedError):
            archive.execute(step)
    archive.execute('restore')
    intact(cache)


def test_restore_resumes_after_partial_write_and_only_reveals_complete_files(cache):
    archive.execute('pack')
    archive.execute('park')
    archive._hidden(cache.master).write_bytes(bytes(range(256)))
    archive.execute('restore')
    intact(cache)
