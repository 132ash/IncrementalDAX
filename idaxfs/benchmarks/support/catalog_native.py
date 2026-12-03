"""Load optional codecs from the selected implementation and pin readonly buffers."""
import ctypes as C
import os
from pathlib import Path
import sys


class Buffer(C.Structure):
    _fields_=[('buf',C.c_void_p),('obj',C.c_void_p),('length',C.c_ssize_t),
        ('itemsize',C.c_ssize_t),('readonly',C.c_int),('ndim',C.c_int),
        ('format',C.c_void_p),('shape',C.c_void_p),('strides',C.c_void_p),
        ('suboffsets',C.c_void_p),('internal',C.c_void_p)]


_loaded={}


def copy_library(source,target):
    with source.open('rb') as reader,target.open('wb') as writer:
        while chunk:=reader.read(1<<20):writer.write(chunk)


def codec(*,load=True):
    if sys.byteorder!='little':return None
    scripts=os.environ.get('IDAX_GUEST_SCRIPTS')
    control=os.environ.get('IDAX_CONTROL_ROOT')
    root=Path(scripts or control).parents[1] if scripts or control else Path(__file__).resolve().parents[2]
    if root in _loaded:return _loaded[root]
    if not load:return None
    path=root/'build/catalog-runtime.so'
    if not path.is_file():path=root/'build/catalog-codec.so'
    if not path.is_file():_loaded[root]=None;return None
    if str(root).startswith('/host'):
        target=Path('/run/idax-'+path.name);copy_library(path,target);path=target
    library=C.CDLL(str(path))
    library.idax_catalog_validate.argtypes=[C.c_void_p,*([C.c_uint64]*4),C.c_void_p,C.c_uint64,C.c_void_p,C.c_uint64]
    library.idax_catalog_validate.restype=C.c_int
    library.idax_catalog_decode.argtypes=[C.c_void_p,C.c_uint64,C.c_void_p,C.c_uint64]
    library.idax_catalog_decode.restype=C.c_int64
    if hasattr(library,'idax_catalog_identities'):
        library.idax_catalog_identities.argtypes=[C.c_void_p,*([C.c_uint64]*4),C.c_void_p,C.c_uint64,C.c_void_p]
        library.idax_catalog_identities.restype=C.c_int
    _loaded[root]=library
    return library


def validate(library,mapping,base,index,count,windows,batches):
    acquire=C.pythonapi.PyObject_GetBuffer;release=C.pythonapi.PyBuffer_Release
    acquire.argtypes=[C.py_object,C.POINTER(Buffer),C.c_int];acquire.restype=C.c_int
    release.argtypes=[C.POINTER(Buffer)];release.restype=None
    window_data=(C.c_uint64*(len(windows)*3))(*(v for r in windows for v in r))
    batch_data=(C.c_uint64*(len(batches)*3))(*(v for r in batches for v in r))
    buffer=Buffer();acquire(mapping,C.byref(buffer),0)
    try:return library.idax_catalog_validate(buffer.buf,buffer.length,base,index,count,window_data,len(windows),batch_data,len(batches))
    finally:release(C.byref(buffer))


def identity_sizes(library,base,rows):
    from array import array
    acquire=C.pythonapi.PyObject_GetBuffer;release=C.pythonapi.PyBuffer_Release
    acquire.argtypes=[C.py_object,C.POINTER(Buffer),C.c_int];acquire.restype=C.c_int
    release.argtypes=[C.POINTER(Buffer)];release.restype=None
    result=[];buffer=Buffer();acquire(base.mapping,C.byref(buffer),0)
    try:
        for first in range(0,len(rows),8192):
            batch=rows[first:first+8192]
            keys=array('Q',(r[k] for r in batch for k in ('ino','generation')))
            sizes=(C.c_uint64*len(batch))()
            status=library.idax_catalog_identities(buffer.buf,buffer.length,base.base,base.index,
                base.count,keys.buffer_info()[0],len(batch),sizes)
            if status:raise ValueError('catalog identity lookup bounds')
            result.extend(None if size==(1<<64)-1 else size for size in sizes)
        return result
    finally:release(C.byref(buffer))
