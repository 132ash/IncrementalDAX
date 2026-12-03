"""Bounded binary dynamic catalog queries; every reply describes one live VM."""
import json
import struct
import ctypes as C
import errno
import os
from pathlib import Path

HEADER=struct.Struct('<8sII')
IDENTITY=struct.Struct('<3Q')
FILE=struct.Struct('<4Q')
EXTENT=struct.Struct('<5Q')
CHANGE=struct.Struct('<4Q')
RANGE=struct.Struct('<8Q')
MAX_FILES=1024
MAX_DATA=2<<20
FIELDS=('logical','offset','length','binding','generation')
NATIVE=None


def initialize_native():
    global NATIVE
    from catalog_native import codec,copy_library
    library=codec()
    if library is not None and hasattr(library,'idax_catalog_query'):
        library.idax_catalog_query.argtypes=[C.c_int,C.c_int,C.c_void_p,C.c_uint64,C.c_void_p,C.c_uint64,C.c_void_p]
        library.idax_catalog_query.restype=C.c_int64
        NATIVE=library;return
    scripts=os.environ.get('IDAX_GUEST_SCRIPTS')
    root=Path(scripts).parents[1] if scripts else Path(__file__).resolve().parents[2]
    path=root/'build/catalog-query.so'
    if not path.is_file():return
    if str(root).startswith('/host'):
        target=Path('/run/idax-catalog-query.so');copy_library(path,target);path=target
    library=C.CDLL(str(path))
    library.idax_catalog_query.argtypes=[C.c_int,C.c_int,C.c_void_p,C.c_uint64,C.c_void_p,C.c_uint64,C.c_void_p]
    library.idax_catalog_query.restype=C.c_int64
    NATIVE=library


def native_query(root,control,payload):
    capacity=min(MAX_DATA,max(65536,max(0,len(payload)-HEADER.size)//IDENTITY.size*256))
    totals=[0]*7;attempts=0
    while True:
        storage=C.create_string_buffer(capacity);metrics=(C.c_uint64*7)();attempts+=1
        size=NATIVE.idax_catalog_query(root,control,payload,len(payload),storage,capacity,metrics)
        for n in range(6):totals[n]+=metrics[n]
        totals[6]=max(totals[6],metrics[6])
        if size!=-errno.ENOSPC:break
        if capacity==MAX_DATA:raise OverflowError('native query response bound')
        del storage
        capacity=min(MAX_DATA,capacity*2)
    if size<0:raise OSError(-size,os.strerror(-size))
    return C.string_at(storage,size),dict(zip(('handle_open_ns','query_ns','queried_files','range_ioctls',
        'range_requested_bytes','stale','range_buffer_bytes'),totals),response_capacity_bytes=capacity,attempts=attempts)


def identities(rows,mode):
    if mode not in (1,2) or not 0<len(rows)<=MAX_FILES:raise ValueError('catalog query request count')
    body=bytearray(HEADER.size+len(rows)*IDENTITY.size)
    HEADER.pack_into(body,0,b'IDAXIDS1',mode,len(rows))
    for n,row in enumerate(rows):
        values=tuple(row[k] for k in ('ino','generation','size'))
        if any(type(v) is not int or not 0<=v<(1<<64) for v in values):raise ValueError('catalog query identity')
        if values[0]>0xffffffff or values[1]>0xffffffff or values[2]>=(1<<63):raise ValueError('catalog query identity bounds')
        IDENTITY.pack_into(body,HEADER.size+n*IDENTITY.size,*values)
    return bytes(body)


def decode_identities(data):
    if not isinstance(data,bytes) or len(data)<HEADER.size:raise ValueError('catalog query header')
    magic,mode,count=HEADER.unpack_from(data)
    if magic!=b'IDAXIDS1' or mode not in (1,2) or not 0<count<=MAX_FILES or len(data)!=HEADER.size+count*IDENTITY.size:
        raise ValueError('catalog query bounds')
    rows=[]
    for ino,generation,size in IDENTITY.iter_unpack(memoryview(data)[HEADER.size:]):
        if ino>0xffffffff or generation>0xffffffff or size>=(1<<63):raise ValueError('catalog query identity bounds')
        rows.append(dict(ino=ino,generation=generation,size=size))
    return mode,rows


def reply(data,metrics):
    if len(data)>MAX_DATA:raise ValueError('catalog query response bound')
    metadata=json.dumps(metrics,separators=(',',':')).encode()
    return HEADER.pack(b'IDAXQRY1',len(metadata),len(data))+metadata+data


def decode_reply(data):
    if not isinstance(data,bytes) or len(data)<HEADER.size:raise ValueError('catalog query response header')
    magic,metadata,size=HEADER.unpack_from(data)
    if magic!=b'IDAXQRY1' or metadata>65536 or size>MAX_DATA or HEADER.size+metadata+size!=len(data):
        raise ValueError('catalog query response bounds')
    return memoryview(data)[HEADER.size+metadata:],json.loads(data[HEADER.size:HEADER.size+metadata])


def extents(data):
    if len(data)%EXTENT.size:raise ValueError('catalog query extent alignment')
    return [dict(zip(FIELDS,row)) for row in EXTENT.iter_unpack(data)]


def range_files(data):
    if len(data)%RANGE.size:raise ValueError('catalog range alignment')
    result=[]
    for ino,generation,size,logical,offset,length,binding,epoch in RANGE.iter_unpack(data):
        if (not ino or not length or (logical|offset|length)%4096 or
                logical>size or length>size-logical or binding>=1024 or not epoch):
            raise ValueError('catalog range bounds')
        identity=(ino,generation,size)
        if not result or identity!=tuple(result[-1][key] for key in ('ino','generation','size')):
            if result and ino<=result[-1]['ino']:raise ValueError('catalog range identity order')
            result.append(dict(ino=ino,generation=generation,size=size,extents=[]))
        ranges=result[-1]['extents']
        if ranges and logical<ranges[-1]['logical']+ranges[-1]['length']:
            raise ValueError('catalog range overlap')
        ranges.append(dict(logical=logical,offset=offset,length=length,binding=binding,generation=epoch))
    return result


def files(data):
    result=[];at=0
    while at<len(data):
        if len(data)-at<FILE.size:raise ValueError('catalog query file header')
        ino,generation,size,count=FILE.unpack_from(data,at);at+=FILE.size
        if count>(len(data)-at)//EXTENT.size:raise ValueError('catalog query file extents')
        end=at+count*EXTENT.size
        result.append(dict(ino=ino,generation=generation,size=size,extents=extents(data[at:end])))
        at=end
    return result


def intersect(extents,resident,size):
    previous=0
    for row in resident:
        begin,length=row['logical'],row['length']
        if length<=0 or (begin|length)%4096 or begin<previous or begin+length>(size+4095)//4096*4096:
            raise ValueError('resident query range bounds')
        previous=begin+length
    result=[];i=j=0
    while i<len(extents) and j<len(resident):
        e,r=extents[i],resident[j]
        end_e=e['logical']+e['length'];end_r=r['logical']+r['length']
        begin=max(e['logical'],r['logical']);end=min(end_e,end_r)
        if begin<end:result.append(dict(e,logical=begin,offset=e['offset']+begin-e['logical'],length=end-begin))
        if end_e<=end_r:i+=1
        else:j+=1
    return result
