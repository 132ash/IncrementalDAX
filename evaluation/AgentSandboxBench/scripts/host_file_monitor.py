"""Read the residency of a pinned file without touching its data pages."""
import ctypes
import os
from pathlib import Path

import numpy as np

PAGE = 4096


def mincore_permission(fd, info):
    """Establish permission on the pinned inode before trusting mincore's bits."""
    status = dict(line.split(':', 1) for line in Path('/proc/thread-self/status').read_text().splitlines()
                  if ':' in line)
    uids = list(map(int, status['Uid'].split()))
    gids = list(map(int, status['Gid'].split()))
    caps = int(status['CapEff'], 16)
    uid_map = Path('/proc/thread-self/uid_map').read_text().split()
    host_ids = uid_map == ['0', '0', '4294967295']
    # The full host UID map avoids mistaking an unmapped inode's overflow UID
    # for ownership. In other namespaces we require the kernel write check.
    if host_ids and caps & (1 << 3):
        basis = 'HOST_CAP_FOWNER'
    elif host_ids and uids[3] == info.st_uid:
        basis = 'HOST_INODE_OWNER'
    elif (uids[1] == uids[3] and gids[1] == gids[3]
          and os.access(f'/proc/thread-self/fd/{fd}', os.W_OK, effective_ids=True)):
        # Follow our pinned FD, not the original pathname, including unlinked
        # files. access uses effective IDs; require them to match filesystem IDs.
        basis = 'PINNED_FD_WRITABLE'
    else:
        raise PermissionError('mincore residency permission not established; kernel may return all ones')
    return dict(basis=basis, fsuid=uids[3], cap_eff=hex(caps), uid_map=uid_map)


def resident_vector(fd, size):
    """Bare mincore with PROT_NONE: cannot fault data, including all-cold files.

    CAP_FOWNER (or ownership) is required to avoid Linux's synthetic all-ones
    answer. The descriptor stays pinned until the identity has been checked.
    """
    mincore_permission(fd,os.fstat(fd))
    vector=np.zeros((size+PAGE-1)//PAGE,dtype=np.uint8)
    libc=ctypes.CDLL(None,use_errno=True)
    libc.mmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_long]
    libc.mmap.restype=ctypes.c_void_p
    libc.mincore.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_void_p]
    libc.munmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t]
    for first in range(0,len(vector),131072):
        length=min(131072*PAGE,size-first*PAGE)
        address=libc.mmap(None,length,0,1,fd,first*PAGE)
        if address==ctypes.c_void_p(-1).value:raise OSError(ctypes.get_errno(),'resident mmap failed')
        try:
            if libc.mincore(address,length,vector[first:].ctypes.data):
                raise OSError(ctypes.get_errno(),'resident mincore failed')
        finally:
            if libc.munmap(address,length):raise OSError(ctypes.get_errno(),'resident munmap failed')
    return vector
