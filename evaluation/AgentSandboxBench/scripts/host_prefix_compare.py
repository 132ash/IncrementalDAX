"""Resolve owned Firecracker drives for device verification."""
import json
from pathlib import Path
import stat


def drives_for_vm(vm):
    from host_sandbox_monitor import UnixHTTP,identity
    assert identity(vm['pid'])=={k:vm[k] for k in ('pid','start_ticks','boot_id')}
    connection=UnixHTTP(vm['api_socket'])
    try:
        connection.request('GET','/vm/config');response=connection.getresponse()
        if response.status!=200:raise RuntimeError('GET /vm/config status '+str(response.status))
        # Never save the complete VM configuration or MMDS body.
        drives=json.loads(response.read(1024*1024))['drives']
    finally:connection.close()
    rows=[]
    for drive in drives:
        target=Path(drive['path_on_host'])
        path=Path('/proc')/str(vm['pid'])/('root' if target.is_absolute() else 'cwd')/str(target).lstrip('/')
        info=path.stat();block=stat.S_ISBLK(info.st_mode)
        assert block or stat.S_ISREG(info.st_mode)
        rows.append(dict(drive_id=drive['drive_id'],is_read_only=drive['is_read_only'],direct=drive.get('direct'),
            is_root_device=drive['is_root_device'],path=str(path),device=info.st_dev,
            inode=info.st_ino,rdev=info.st_rdev,block_device=block))
    assert identity(vm['pid'])=={k:vm[k] for k in ('pid','start_ticks','boot_id')}
    return rows
