"""Exact small-file working sets and sparse sealed-source layouts for K2."""
import json
import os
from pathlib import Path
import struct

PAGE=4096
SPAN=2<<20
SIZES=[4096]*512+[16384]*384+[65536]*384
assert sum(SIZES)==32<<20


def create(tree):
    directory=tree/'lightweight-k2';directory.mkdir()
    for n,size in enumerate(SIZES):
        (directory/str(n)).write_bytes(bytes([65+n%26])*size)


def paths():
    return ['lightweight-k2/'+str(n) for n in range(len(SIZES))]


def relocate(raw,packed,layouts,scattered):
    """Write a sealed LSMT file whose disk bytes equal raw, including metadata.

    Only the backing coordinates change. Empty source gaps are sparse holes;
    the complete disk index still resolves every virtual block to its bytes.
    """
    source=packed/'base.data'
    temporary=packed/'relocated.data'
    with source.open('rb') as stream:header=bytearray(stream.read(PAGE))
    if struct.unpack_from('<Q',header)[0]!=0x00020100544d534c:
        raise ValueError('LSMT header')
    size=raw.stat().st_size
    selected=sorted((r for r in layouts if r['file'].startswith('lightweight-k2/')),
                    key=lambda r:int(r['file'].split('/')[-1]))
    if [r['size'] for r in selected]!=SIZES:raise ValueError('K2 working set')
    patches=[];coordinates=[]
    with raw.open('rb') as disk,temporary.open('xb') as out:
        out.write(header)
        while data:=disk.read(1<<20):out.write(data)
        cursor=(out.tell()+SPAN-1)//SPAN*SPAN
        for row in selected:
            begin=cursor
            for e in row['extents']:
                length=min(e['length'],row['size']-e['logical'])
                if min(e['physical'],length)<0 or (e['physical']|length)%PAGE:
                    raise ValueError('K2 complete mapped pages')
                disk.seek(e['physical']);data=disk.read(length)
                n=int(row['file'].split('/')[-1])
                if data!=bytes([65+n%26])*length:raise ValueError('K2 raw bytes')
                out.seek(cursor);out.write(data)
                patches.append((e['physical'],length,cursor))
                cursor+=length
            coordinates.append(dict(file=row['file'],offset=begin,length=cursor-begin))
            if scattered:cursor=begin+SPAN
        mappings=[]
        def add(logical,length,offset):
            while length:
                count=min(length,16376*512)
                mappings.append((logical,count,offset))
                logical+=count;offset+=count;length-=count
        logical=0
        for begin,length,offset in sorted(patches):
            if begin<logical or begin+length>size:raise ValueError('K2 disk overlap')
            add(logical,begin-logical,PAGE+logical)
            add(begin,length,offset);logical=begin+length
        add(logical,size-logical,PAGE+logical)
        index_offset=(cursor+PAGE-1)//PAGE*PAGE;out.seek(index_offset)
        for logical,length,offset in mappings:
            out.write(struct.pack('<QQ',logical//512|((length//512)<<50),offset//512))
        out.write(b'\xff'*((-len(mappings)*16)%512))
        out.write(b'\0'*((-out.tell())%PAGE))
        trailer=bytearray(header)
        struct.pack_into('<IQQQ',trailer,28,6,index_offset,len(mappings),size)
        out.write(trailer);out.flush();os.fsync(out.fileno())
    # Independently decode the wire index and compare every disk byte.
    compared=0
    with temporary.open('rb') as data,raw.open('rb') as disk:
        data.seek(-PAGE,os.SEEK_END);footer=data.read(PAGE)
        offset,count,disk_size=struct.unpack_from('<QQQ',footer,32)
        if disk_size!=size:raise ValueError('K2 index disk length')
        data.seek(offset);wire=data.read(count*16)
        for at in range(0,len(wire),16):
            low,high=struct.unpack_from('<QQ',wire,at)
            logical=(low&((1<<50)-1))*512;length=(low>>50)*512
            if logical!=compared or high>>55:raise ValueError('K2 index coverage')
            data.seek(high*512)
            while length:
                n=min(length,1<<20)
                if data.read(n)!=disk.read(n):raise ValueError('K2 disk differs')
                length-=n;compared+=n
        if compared!=size:raise ValueError('K2 missing disk bytes')
    temporary.chmod(0o444)
    temporary.replace(source)
    result=dict(layout='scattered' if scattered else 'compact',files=len(SIZES),
        working_bytes=sum(SIZES),spacing=SPAN if scattered else None,
        source_bytes=source.stat().st_size,allocated_bytes=source.stat().st_blocks*512,
        disk_compared_bytes=compared,byte_equal=True,coordinates=coordinates)
    (packed/'lightweight-input.json').write_text(json.dumps(result,indent=2)+'\n')
    return result
