"""Immutable image payloads, private per-run metadata, and cold-state evidence.

Only an owned, stopped preparation session may populate this cache. Runtime
GC sees private directory entries; it can never unlink the preparation tree.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import re

from host_file_pfn_query import resident_vector, PAGE

VERSION='asb-prepared-images-v2'
IDENTITY=('device','inode','size','mtime_ns')


def identity(path):
    info=Path(path).stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):raise ValueError('prepared cache requires regular files')
    return dict(zip(IDENTITY,(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)))


def image_reference(target,workload):
    spec=workload['spec'];image=spec['image'];override=target.get('images',{}).get(spec['task_id'])
    if override and override.get('source_digest')!=image['digest']:
        raise ValueError('image mapping source digest mismatch')
    reference=override['reference'] if override else image['reference']
    if image.get('digest_type')=='manifest' and reference.rsplit('@',1)[-1]!=image.get('digest'):
        raise ValueError('runtime image differs from frozen manifest')
    if not re.fullmatch(r'[^@\s]+@sha256:[0-9a-f]{64}',reference):raise ValueError('runtime image requires a manifest digest; supply a pinned local images mapping')
    return reference


def cache_key(target,profile,kernel,workloads):
    root=Path(target['idax_root'])
    binaries=[Path(target.get('server',root/'build/cargo/release/server'))]
    if target.get('artifacts'):
        if profile['name'] != target['backend']:
            raise ValueError('cache preparation backend differs from build target')
        binaries = [Path(p) for p in target['artifacts'].values()]
    elif profile['storage_mode']=='idax':
        binaries.append(root/'build/cargo/release/idax-native')
    excluded = {'IDAX_FORK_TIMELINE', 'IDAX_NATIVE_GC_TRACE'}
    if 'capture_options' in target:
        # These knobs only run after boot. Use the very same pinned base inode.
        from evaluation.workloads.runner.vm.target import capture_options
        excluded.update(capture_options(target, profile))
    spec=dict(version=VERSION,backend=profile['name'],build_id=target.get('build_id'),
        storage_mode=profile['storage_mode'],guest_kernel_sha256=kernel.get('sha256'),
        lower_direct_io=profile.get('lower_direct_io'), damon=profile.get('damon'),
        tools_version=target.get('tools_version'), conversion_env={
            k:v for k,v in profile['env'].items() if k not in excluded},
        images=sorted({image_reference(target,w) for w in workloads}),
        binaries={str(p.resolve()):identity(p) for p in binaries})
    if 'host_source' in target:
        spec['host_source'] = target['host_source']
    if 'standard_prefault' in target:
        spec['standard_prefault'] = target['standard_prefault']
    if target.get('fair'):
        from evaluation.workloads.runner.vm.damon import boot_args
        memory, = {w['spec']['memory_mib'] for w in workloads}
        spec.update(fair=True, boot_args=boot_args(memory, expedited=target.get('guest_expedited', False)),
                    upper_direct_io=profile['upper_direct_io'],
                    body_direct_io=profile['body_direct_io'], runtime_upper_mode='hybridLogStructured')
    if target.get('service_template'):
        raise ValueError('manifest runs do not accept external service templates')
    return hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest(),spec


def cache_files(root):
    root=Path(root)
    for name in ('commits','configs','index','indexes'):
        directory=root/'service/image-cache'/name
        if directory.exists():
            for path in sorted(directory.rglob('*')):
                if path.is_symlink():raise ValueError('prepared cache cannot contain symlinks')
                if path.is_file():yield path
    directory=root/'native-cache'
    if directory.exists():
        for path in sorted(directory.rglob('*')):
            if path.is_symlink():raise ValueError('prepared cache cannot contain symlinks')
            if path.is_file() and path.name!='cache.lock':yield path


def seal_cache(root,storage_mode):
    root=Path(root);rows=[]
    for path in cache_files(root):
        # Metadata is copied and rebased; payload/index bytes are hardlinked.
        metadata=path.suffix=='.json'
        path.chmod(0o444)
        row=dict(path=str(path.relative_to(root)),metadata=metadata,**identity(path))
        rows.append(row)
    validate_payload(rows,storage_mode)
    return rows


def validate_payload(rows,storage_mode):
    if not any(r['path'].endswith('/overlaybd.commit') for r in rows):
        raise ValueError('preparation did not produce local OverlayBD commits')
    if storage_mode=='idax' and not any(r['path'].startswith('native-cache/base-') and r['path'].endswith('/base.data') for r in rows):
        raise ValueError('preparation did not produce a native base')
    if storage_mode=='idax' and not any(r['path']=='native-cache/catalog.json' for r in rows):
        raise ValueError('preparation did not produce a native catalog')


def validate_cache(root,rows):
    root=Path(root).resolve()
    for row in rows:
        path=root/row['path']
        if not path.resolve().is_relative_to(root) or identity(path)!={k:row[k] for k in IDENTITY}:
            raise ValueError('prepared cache identity changed: '+str(path))


def install_cache(prepared,output):
    """Hardlink immutable bytes; rebuild path/identity-bearing JSON privately."""
    root=Path(prepared['root']).resolve();output=Path(output).resolve()
    validate_cache(root,prepared['files'])
    aliases=[str(root)]
    if prepared.get('runtime_alias'):aliases.append(prepared['runtime_alias'])
    def rebase(value):
        if isinstance(value,str):
            for alias in aliases:
                if value==alias or value.startswith(alias+'/'):return str(output)+value[len(alias):]
        elif isinstance(value,list):return [rebase(v) for v in value]
        elif isinstance(value,dict):return {k:rebase(v) for k,v in value.items()}
        return value
    files=[]
    for row in prepared['files']:
        source=root/row['path'];dest=output/row['path'];dest.parent.mkdir(parents=True,exist_ok=True)
        if row['metadata']:
            with dest.open('x') as stream:json.dump(rebase(json.loads(source.read_text())),stream)
        else:
            # EXDEV is intentional: copying would lose page-cache identity.
            os.link(source,dest,follow_symlinks=False)
            if identity(dest)!=identity(source):raise ValueError('prepared hardlink identity mismatch')
        files.append(dict(path=str(dest),shared=not row['metadata'],**identity(dest)))
    catalog=output/'native-cache/catalog.json'
    if catalog.exists():
        entries=json.loads(catalog.read_text())
        for entry in entries:
            for item in entry['key']['files']:
                path=Path(item['path'])
                if not path.is_relative_to(output):raise ValueError('native cache key escapes experiment')
                info=identity(path);item['identity']=[info[k] for k in IDENTITY]
            if not Path(entry['root']).is_relative_to(output):raise ValueError('native root escapes experiment')
        catalog.write_text(json.dumps(entries)+'\n')
    return dict(root=str(root),files=files,
        native_bases=sorted(p.name for p in (output/'native-cache').glob('base-*')))


def backing_residency(installed, *, evict=False):
    """No data reads; the call itself cannot warm the measured backing."""
    rows=[];seen=set();by_kind={}
    for row in installed['files']:
        if not row['shared']:continue
        key=(row['device'],row['inode'])
        if key in seen:continue
        seen.add(key);path=Path(row['path'])
        if identity(path)!={k:row[k] for k in IDENTITY}:raise ValueError('prepared backing changed')
        fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW)
        try:
            info=os.fstat(fd)
            if (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)!=tuple(row[k] for k in IDENTITY):
                raise ValueError('prepared backing replaced while opening')
            if evict:os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
            resident=int((resident_vector(fd,row['size'])&1).sum())*PAGE
            # A native cache also contains the OverlayBD conversion inputs.
            # Their residency is not a measure of how warm the native base is.
            kind = ('overlaybd' if path.name=='overlaybd.commit' else
                    'native_base' if path.name in ('base.data','base.index','root.nodes') else 'other')
            group=by_kind.setdefault(kind,dict(files=0,page_bytes=0,resident_bytes=0))
            group['files']+=1
            group['page_bytes']+=(row['size']+PAGE-1)//PAGE*PAGE
            group['resident_bytes']+=resident
            rows.append(dict(path=str(path),resident_bytes=resident,device=key[0],inode=key[1]))
        finally:os.close(fd)
    return dict(resident_bytes=sum(r['resident_bytes'] for r in rows),files=rows,by_kind=by_kind)


def validate_installed(installed,output):
    for row in installed['files']:
        if row['shared'] and identity(row['path'])!={k:row[k] for k in IDENTITY}:
            raise ValueError('runtime modified a prepared immutable backing')
    if sorted(p.name for p in (Path(output)/'native-cache').glob('base-*'))!=installed['native_bases']:
        raise ValueError('runtime reconverted a native base inside the measured cgroup')
    if installed.get('require_prepared'):
        # The snapshot repository owns its own managed-layers. Only look for
        # new image conversions in the source image commit store.
        store=Path(output)/'service/image-cache/commits'
        prepared={Path(r['path']) for r in installed['files'] if r['shared']}
        if any(p not in prepared for p in store.rglob('overlaybd.commit')):
            raise ValueError('runtime converted an extra OverlayBD image inside the measured cgroup')
