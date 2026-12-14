"""Associate live user-rootfs lowers using metadata only; never read layer data."""
import json
import os
from pathlib import Path
import stat


def file_identity(path):
    info=path.stat()
    if not stat.S_ISREG(info.st_mode):raise ValueError('lower is not a regular file')
    return dict(device=info.st_dev,inode=info.st_ino,size=info.st_size,mtime_ns=info.st_mtime_ns)


def local_path(name,config,process):
    if '://' in name:raise ValueError('lower has no confirmed local path')
    path=Path(name)
    return process/'root'/str(path).lstrip('/') if path.is_absolute() else config.parent/path


def lower_file(lower,config,process):
    # Match OverlayBD: explicit file first, then commit, then legacy sealed name.
    if lower.get('targetFile') or lower.get('gzipIndex') or lower.get('targetDigest'):
        raise ValueError('auxiliary lower files are outside this query')
    if lower.get('file'):return local_path(lower['file'],config,process)
    if lower.get('dir'):
        directory=local_path(lower['dir'],config,process)
        for name in ('overlaybd.commit','overlaybd.sealed'):
            path=directory/name
            try:path.stat()
            except FileNotFoundError:continue
            return path
    raise ValueError('no local lower file; remote or unresolved lower')


def live_image_config(process):
    process = Path(process)
    for name in ('native', 'overlaybd', 'idax-restored'):
        path = process/'cwd'/name/'image.json'
        if path.is_file():
            return path
    raise FileNotFoundError('no current rootfs image config: ' + str(process))


def image_layers(image, config, process):
    """Return metadata references, including native radix nodes, without payload I/O."""
    if not image.get('nativeIndex'):
        return image.get('lowers', []), []
    path = local_path(image['nativeIndex'], config, process)
    before = file_identity(path)
    root = json.loads(path.read_text())
    if file_identity(path) != before:
        raise ValueError('native index changed while reading')
    layers = [dict(resolved_path=str(path), category='idax_native_index')]
    for name, category in (('sources', 'idax_native_body'), ('nodes', 'idax_native_index')):
        for row in root[name]:
            if row:
                layers.append(dict(resolved_path=str(local_path(row['path'], path, process)), category=category))
    return layers, [dict(path=str(path), identity=before)]


def backing_inventory(configs, *, process=None):
    """All current backing files, deduplicated by (device,inode); no stale restores."""
    objects = {}
    for config in map(Path, configs):
        if config.parent.name == 'idax-restored' and (config.parent.parent/'native/image.json').is_file():
            continue
        proc = Path(process) if process is not None else None
        def resolve(name, relative=config):
            if proc is not None:return local_path(name, relative, proc)
            path = Path(name)
            # Match OverlayBD's lexically_normalize_path before following the
            # service's short runtime alias. Resolving '..' through the symlink
            # instead can point at a different ancestor in the real workspace.
            return Path(os.path.normpath(path if path.is_absolute() else relative.parent/path))
        before = file_identity(config); value = json.loads(config.read_text())
        refs = []
        is_memory=config.name=='mem_image.json' or config.parent.name=='memory'
        if value.get('committed') is not None and config.parent.name=='records' and config.parent.parent.name=='catalog':
            committed=value['committed'];repository=config.parents[2]
            for row in committed['memory_layers']:
                refs.append((repository/'managed-layers'/(row['digest'].replace(':','_').replace('/','_')+'.overlaybd.commit'),'ram_snapshot_backing'))
            for row in committed['rootfs_layers']:
                if 'Managed' in row:
                    digest=row['Managed']['digest']
                    refs.append((repository/'managed-layers'/(digest.replace(':','_').replace('/','_')+'.overlaybd.commit'),'rootfs_body'))
        elif value.get('nativeIndex'):
            index = resolve(value['nativeIndex']);index_before=file_identity(index);root = json.loads(index.read_text())
            if file_identity(index)!=index_before:raise ValueError('native root changed while reading')
            refs.append((index, 'idax_native_index'))
            for name, category in (('sources','idax_native_body'),('nodes','idax_native_index')):
                refs.extend((resolve(row['path'], index), category) for row in root[name] if row)
        else:
            for lower in value.get('lowers', []):
                path = lower_file(lower, config, proc) if proc is not None else resolve(lower['file'])
                refs.append((path, 'ram_snapshot_backing' if is_memory else 'rootfs_body'))
        refs.extend((resolve(value['upper'][key]), 'ram_snapshot_backing' if is_memory else 'rootfs_upper_'+key)
                    for key in ('data','index') if value.get('upper',{}).get(key))
        for path, category in refs:
            info = file_identity(path); key = (info['device'], info['inode'])
            row = objects.setdefault(key, dict(**info, path=str(path), categories=[], configs=[]))
            if any(row[k] != info[k] for k in info):raise ValueError('backing version changed')
            if category not in row['categories']:row['categories'].append(category)
            row['configs'].append(str(config))
        if file_identity(config) != before:raise ValueError('image config changed')
    return list(objects.values())


def rootfs_inventory(bindings,inventory,opened,restored,*,proc_root=Path('/proc')):
    """Record ordered references and deduplicate by inode, not digest or path."""
    guests={};objects={}
    for role,vm in bindings.items():
        process=proc_root/str(vm['pid'])
        try:config=live_image_config(process)
        except FileNotFoundError:config=process/'cwd/overlaybd/image.json'
        guest=dict(pid=vm['pid'],image_config=str(config),template=restored.get(role),
            status='UNKNOWN',lowers=[],resident_bytes=None,
            upper=dict(status='NOT_REQUESTED',resident_bytes=None))
        guests[role]=guest
        try:
            drives=[r for r in inventory[role] if r['drive_id']=='user_rootfs']
            if len(drives)!=1 or not drives[0]['block_device']:raise ValueError('no unique user_rootfs block device')
            guest['drive']=dict(drives[0])
            before=file_identity(config)
            image=json.loads(config.read_text())
            if file_identity(config)!=before:raise ValueError('rootfs config changed during reading')
            guest['config_identity']=before
            lowers, guest['native_metadata'] = image_layers(image, config, process)
            if not isinstance(lowers,list) or not lowers:raise ValueError('no rootfs lowers')
            guest['upper'].update({k:image.get('upper',{}).get(k,'') for k in ('data','index')})
            for index,lower in enumerate(lowers):
                if not isinstance(lower,dict):raise ValueError('invalid rootfs lower metadata')
                row=dict(index=index,status='UNKNOWN',resident_bytes=None,
                    reference={k:lower[k] for k in ('file','dir','digest','uuid','size','targetFile','gzipIndex','targetDigest') if k in lower})
                guest['lowers'].append(row)
                try:
                    path=Path(lower['resolved_path']) if 'resolved_path' in lower else lower_file(lower,config,process)
                    info=file_identity(path)
                    descriptors=opened.get((info['device'],info['inode']),[])
                    if not descriptors and not (lower.get('category')=='idax_native_index' and path.suffix=='.json'):
                        raise ValueError('lower is not open in the owned service')
                    row.update(info,path=str(path),status='IDENTIFIED',open_descriptors=descriptors,
                               category=lower.get('category','rootfs_body'))
                except (OSError,ValueError,TypeError) as error:row['error']=str(error)
            if file_identity(config)!=before:raise ValueError('rootfs config changed during inventory')
            guest['status']='IDENTIFIED' if all(r['status']=='IDENTIFIED' for r in guest['lowers']) else 'INCOMPLETE'
        except (OSError,ValueError,KeyError,TypeError) as error:
            guest['error']=str(error)
            # A changing configuration cannot establish any references for this guest.
            for row in guest['lowers']:row.update(status='UNKNOWN',error=str(error))
        for row in guest['lowers']:
            if row['status']!='IDENTIFIED':continue
            key=('regular',row['device'],row['inode'])
            if key not in objects:
                objects[key]=dict(path=row['path'],object_key=list(key),device=row['device'],inode=row['inode'],
                    size=row['size'],mtime_ns=row['mtime_ns'],rdev=0,block_device=False,users=[],templates=[],aliases=[],
                    origin='ACTIVE_ROOTFS_LOWER',resident_bytes=None,categories=[])
            obj=objects[key]
            if row['category'] not in obj['categories']:obj['categories'].append(row['category'])
            if (obj['size'],obj['mtime_ns'])!=(row['size'],row['mtime_ns']):
                obj['error']='lower metadata differs between references'
            if role not in obj['users']:obj['users'].append(role)
            if row['path'] not in obj['aliases']:obj['aliases'].append(row['path'])
            if restored.get(role) and restored[role] not in obj['templates']:obj['templates'].append(restored[role])
    for obj in objects.values():
        obj['status']='UNKNOWN' if 'error' in obj else 'SELECTED' if len(obj['users'])>=2 else 'NOT_REQUESTED_SINGLE_USER'
    complete=all(v['status']=='IDENTIFIED' for v in guests.values()) and all(v['status']!='UNKNOWN' for v in objects.values())
    return dict(status='IDENTIFIED' if complete else 'INCOMPLETE',guests=guests,objects=list(objects.values()),
        scope='Local immutable rootfs lowers referenced by live guests; only >=2 confirmed users selected. Upper, reserved slots and preparation copies are not queried.')


def validate_rootfs_inventory(value):
    """Recheck metadata after residency queries; no payload or process memory read."""
    try:
        for guest in value['guests'].values():
            if guest['status'] not in ('IDENTIFIED','INCOMPLETE'):continue
            if file_identity(Path(guest['image_config']))!=guest['config_identity']:
                raise ValueError('rootfs config changed during query')
            for metadata in guest.get('native_metadata',[]):
                if file_identity(Path(metadata['path'])) != metadata['identity']:
                    raise ValueError('native index changed during query')
            drive=guest['drive'];info=Path(drive['path']).stat()
            if not stat.S_ISBLK(info.st_mode) or (info.st_dev,info.st_ino,info.st_rdev)!=(drive['device'],drive['inode'],drive['rdev']):
                raise ValueError('user_rootfs device changed during query')
            for row in guest['lowers']:
                if row['status']=='IDENTIFIED' and file_identity(Path(row['path']))!={k:row[k] for k in ('device','inode','size','mtime_ns')}:
                    raise ValueError('rootfs lower changed during query')
    except (OSError,ValueError) as error:
        value.update(status='INCOMPLETE',validation_error=str(error))
        raise
