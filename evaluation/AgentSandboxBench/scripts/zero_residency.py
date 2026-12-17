"""Post-service, per-image eviction and its replayable mincore receipt."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import time

from evaluation.workloads.runner.backends import ZERO_POLICY
from host_file_monitor import mincore_permission
from host_file_pfn_query import PAGE, resident_vector
from prepared_image_cache import IDENTITY, cache_files, identity, validate_installed


def require(condition, message):
    if not condition:
        raise ValueError(message)


def cache_digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def image_manifest(prepared, target):
    """Preserve the preparation key and the two build-bound external images."""
    spec = prepared['spec']
    build = json.loads(Path(target['manifest_path']).read_text())
    require(build['manifest_version'] == 2 and build['build_id'] == spec['build_id'],
            'wrong build manifest for image audit')
    external = []
    for kind in ('kernel', 'tools'):
        path = target['artifacts'][kind]
        item = build['artifacts'][kind]
        external.append(dict(kind=kind, path=path, sha256=item['sha256'],
                             **{k: item[k] for k in IDENTITY}))
    for drive, path in sorted(target.get('data_images', {}).items()):
        external.append(dict(kind='task_data', drive=drive, path=path, **identity(path)))
    return dict(spec=spec, cache_key=cache_digest(spec), external=external)


def _inventory(installed):
    """Regenerate the expected unique inodes from the saved install manifest."""
    spec = installed['spec']
    key = cache_digest(spec)
    require(installed['require_prepared'] is True and key == installed['cache_key']
            and Path(installed['root']).name.startswith(key[:16]+'-'), 'wrong prepared cache key')
    rows = {}
    paths = set()
    def add(record, kind):
        path = record['path']
        require(path not in paths and Path(path).is_absolute() and record['size'] > 0,
                'invalid or duplicate image path: ' + path)
        paths.add(path)
        pair = record['device'], record['inode']
        fields = {k: record[k] for k in IDENTITY}
        if pair in rows:
            row = rows[pair]
            require(fields == {k: row[k] for k in IDENTITY} and row['kind'] == kind,
                    'conflicting image aliases')
            row['aliases'].append(path)
        else:
            rows[pair] = dict(path=path, aliases=[], kind=kind, **fields)

    for record in installed['files']:
        path = Path(record['path'])
        require(record['shared'] is (path.suffix != '.json'), 'incorrect prepared payload classification')
        if record['shared']:
            kind = ('overlaybd' if path.name == 'overlaybd.commit' else
                    'native_base' if path.name in ('base.data', 'base.index', 'root.nodes') else
                    'native_upper' if path.name.startswith('upper-') else 'other')
            add(record, kind)
    require(any(Path(p).name == 'overlaybd.commit' for p in paths), 'missing OverlayBD layers')
    if spec['storage_mode'] == 'idax':
        require(installed['native_bases'], 'missing native base')
        for base in installed['native_bases']:
            names = {Path(p).name for p in paths if Path(p).parent.name == base}
            require({'base.data', 'base.index', 'root.nodes'} <= names and
                    any(n.startswith('upper-') and n.endswith('.data') and n[:-5]+'.index' in names
                        for n in names), 'incomplete native base or upper')
    require(sorted(r['kind'] for r in installed['external'] if r['kind'] != 'task_data') == ['kernel', 'tools'],
            'missing external kernel or tools')
    for record in installed['external']:
        if record['kind'] != 'task_data':
            require(spec['binaries'][record['path']] == {k: record[k] for k in IDENTITY},
                    'external image differs from conversion build')
        add(record, record['kind'])
    return list(rows.values())


def _check_paths(installed, session):
    """Compare the installed inventory with service paths and active layer lists."""
    root, config = session.output, session.config
    validate_installed(installed, root)
    cache = root/'service/image-cache'
    require(Path(config['image']['cache']['root_dir']).samefile(cache), 'wrong service image cache')
    tools = Path(config['deps_path'])/'tools'/config['tools']['version']/'tools.ext4'
    actual = {'tools': tools, 'kernel': Path(config['kernel']['image_path'])}
    for record in installed['external']:
        if record['kind'] != 'task_data':
            require(actual[record['kind']].samefile(record['path']), 'wrong external image in service')
    payloads = {Path(r['path']) for r in installed['files'] if r['shared']}
    require(payloads == {p for p in cache_files(root) if p.suffix != '.json'},
            'unlisted or missing installed image file')
    configs = set((cache/'configs').glob('*-image.json'))
    require(configs and len(configs) == len(installed['spec']['images']), 'missing image configuration')
    layers = {Path(layer['file']) for path in configs for layer in json.loads(path.read_text())['lowers']}
    require(layers == {p for p in payloads if p.name == 'overlaybd.commit'},
            'OverlayBD layer list differs from installed files')
    if installed['spec']['storage_mode'] != 'idax':
        return
    native = root/'native-cache'
    require(Path(config['firecracker']['idax_cache']).samefile(native), 'wrong active native cache')
    catalog = json.loads((native/'catalog.json').read_text())
    require({Path(c['root']) for c in catalog} == {native/b/'root.json' for b in installed['native_bases']},
            'wrong native catalog roots')
    require({Path(f['path']) for c in catalog for f in c['key']['files']} == configs | layers,
            'wrong native catalog input files')
    for c in catalog:
        base = Path(c['root'])
        info = json.loads(base.read_text())
        files = {Path(r['path']) for group in ('sources', 'nodes') for r in info[group] if r}
        image = json.loads((base.parent/'image.json').read_text())
        files.update(Path(image['upper'][key]) for key in ('data', 'index'))
        files.update(Path(layer['file']) for layer in image['lowers'])
        require(files <= payloads, 'native index or upper refers to an unlisted file')


def _totals(files):
    groups = {}
    for row in files:
        group = groups.setdefault(row['kind'], dict(files=0, page_bytes=0, resident_bytes=0,
                                                   before_resident_bytes=0))
        group['files'] += 1
        group['page_bytes'] += (row['size']+PAGE-1)//PAGE*PAGE
        for field in ('before_resident_bytes', 'resident_bytes'):
            group[field] += row[field]
    return dict(by_kind=groups, resident_bytes=sum(r['resident_bytes'] for r in files),
                before_resident_bytes=sum(r['before_resident_bytes'] for r in files))


def _pin_and_evict(files):
    """Pin the entire set, then perform distinct precheck, eviction and final passes."""
    with ExitStack() as stack:
        pinned = []
        for row in files:
            fd = os.open(row['path'], os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            require((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) ==
                    tuple(row[k] for k in IDENTITY), 'image identity changed while opening ' + row['path'])
            row['mincore_permission'] = mincore_permission(fd, info)['basis']
            row['before_resident_bytes'] = int((resident_vector(fd, row['size']) & 1).sum()) * PAGE
            pinned.append((fd, row))
        for fd, row in pinned:
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            row['evicted_ns'] = time.monotonic_ns()
        for fd, row in pinned:
            vector = resident_vector(fd, row['size']) & 1
            require(len(vector) == (row['size']+PAGE-1)//PAGE, 'incomplete image mincore scan')
            row['resident_bytes'] = int(vector.sum()) * PAGE
            if row['resident_bytes']:
                row['first_resident_pages'] = vector.nonzero()[0][:32].tolist()
            for path in [row['path'], *row['aliases']]:
                require(identity(path) == {k: row[k] for k in IDENTITY}, 'image replaced: ' + path)
            row['checked_ns'] = time.monotonic_ns()


def check_zero_residency(installed, session, run_id, output, write_json):
    receipt = dict(host_cache_policy=ZERO_POLICY, status='FAIL', run_id=run_id,
                   cache_key=installed['cache_key'], started_ns=time.monotonic_ns(),
                   page_size=PAGE, files=[])
    try:
        require(run_id and os.sysconf('SC_PAGE_SIZE') == PAGE, 'wrong page size or missing run identity')
        _check_paths(installed, session)
        receipt['files'] = _inventory(installed)
        _pin_and_evict(receipt['files'])
        receipt.update(_totals(receipt['files']), checked_ns=time.monotonic_ns())
        require(receipt['resident_bytes'] == 0, 'image residency after eviction: '
                + str(receipt['resident_bytes']) + ' bytes')
        receipt['status'] = 'PASS'
        return receipt
    except Exception as error:
        receipt['error'] = repr(error)
        raise
    finally:
        write_json(Path(output)/'pre-run-backing-residency.json', receipt)


def audit_zero_residency(directory, result):
    """Offline cross-check. No need for the old runtime or access to its image files."""
    receipt = json.loads((Path(directory)/'pre-run-backing-residency.json').read_text())
    installed = json.loads((Path(directory)/'prepared-cache.json').read_text())
    require(receipt['status'] == 'PASS' and receipt['host_cache_policy'] == result['host_cache_policy'] == ZERO_POLICY
            and receipt['run_id'] == result['run_id'] and receipt['page_size'] == PAGE
            and receipt['cache_key'] == result['prepared_cache_key'] == installed['cache_key']
            and installed['spec']['build_id'] == result['build_id']
            and installed['root'] == result['prepared_cache_root']
            and receipt['checked_ns'] <= result['rollout_start_monotonic_ns'],
            'wrong or missing pre-run residency receipt')
    files = receipt['files']
    expected = _inventory(installed)
    require(len(files) == len(expected), 'incomplete image scan')
    for row, record in zip(files, expected):
        require(all(row[k] == v for k, v in record.items())
                and row['mincore_permission'] in ('HOST_CAP_FOWNER', 'HOST_INODE_OWNER', 'PINNED_FD_WRITABLE')
                and receipt['started_ns'] <= row['evicted_ns'] <= row['checked_ns'] <= receipt['checked_ns']
                and type(row['resident_bytes']) is int and row['resident_bytes'] == 0
                and type(row['before_resident_bytes']) is int and row['before_resident_bytes'] % PAGE == 0
                and 0 <= row['before_resident_bytes'] <= (row['size']+PAGE-1)//PAGE*PAGE,
                'invalid image scan: ' + record['path'])
    require(all(receipt[k] == v for k, v in _totals(files).items())
            and receipt['resident_bytes'] == result['pre_run_backing_resident_bytes'] == 0
            and receipt['by_kind'] == result['pre_run_backing_by_kind'], 'inconsistent image residency totals')
    return receipt
