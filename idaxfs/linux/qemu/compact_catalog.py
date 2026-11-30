"""Versioned readonly catalog records with a small writable generation delta."""
from array import array
from bisect import bisect_left
import mmap
import os
from pathlib import Path
import struct
import tempfile

HEADER=struct.Struct('<8sQQ')
RECORD=struct.Struct('<4Q')
EXTENT=struct.Struct('<5Q')
KEYS=('logical','offset','length','binding','generation')


def encode(row):
    return RECORD.pack(row['ino'],row['generation'],row['size'],len(row['extents']))+b''.join(
        EXTENT.pack(*(e[k] for k in KEYS)) for e in row['extents'])


def decode(data,offset=0):
    ino,generation,size,count=RECORD.unpack_from(data,offset)
    return dict(ino=ino,generation=generation,size=size,extents=[dict(zip(KEYS,EXTENT.unpack_from(data,offset+RECORD.size+n*EXTENT.size))) for n in range(count)])


class CompactRecords:
    def __init__(self,directory=None):
        self.directory=directory
        self.delta={};self.ids=array('Q');self.offsets=array('Q')
        self.mapping=self.stream=None

    def __contains__(self,ino):
        if ino in self.delta:return True
        n=bisect_left(self.ids,ino)
        return n<len(self.ids) and self.ids[n]==ino

    def get(self,ino,default=None):
        if ino in self.delta:return decode(self.delta[ino])
        n=bisect_left(self.ids,ino)
        return decode(self.mapping,self.offsets[n]) if n<len(self.ids) and self.ids[n]==ino else default

    def __getitem__(self,ino):
        value=self.get(ino)
        if value is None:raise KeyError(ino)
        return value

    def identity(self,ino,with_count=False):
        if ino in self.delta:data,offset=self.delta[ino],0
        else:
            n=bisect_left(self.ids,ino)
            if n==len(self.ids) or self.ids[n]!=ino:return None
            data,offset=self.mapping,self.offsets[n]
        key,generation,size,count=RECORD.unpack_from(data,offset)
        value=dict(ino=key,generation=generation,size=size)
        if with_count:value['extent_count']=count
        return value

    def __setitem__(self,ino,row):
        if ino!=row['ino']:raise ValueError('catalog inode mismatch')
        self.delta[ino]=encode(row)

    def freeze(self):
        if self.mapping is not None:return
        if self.directory:self.stream=(Path(self.directory)/'catalog.v1').open('w+b')
        else:self.stream=tempfile.TemporaryFile()
        self.stream.write(HEADER.pack(b'IDAXCAT1',1,0))
        for ino,record in sorted(self.delta.items()):
            self.ids.append(ino);self.offsets.append(self.stream.tell());self.stream.write(record)
        index_offset=self.stream.tell()
        for ino,offset in zip(self.ids,self.offsets):self.stream.write(struct.pack('<QQ',ino,offset))
        self.stream.seek(0);self.stream.write(HEADER.pack(b'IDAXCAT1',1,index_offset));self.stream.flush()
        self.mapping=mmap.mmap(self.stream.fileno(),0,access=mmap.ACCESS_READ)
        self.delta.clear()

    def clone(self):
        result=type(self)(self.directory)
        result.ids=self.ids;result.offsets=self.offsets;result.delta=self.delta.copy()
        if self.mapping is not None:
            result.stream=os.fdopen(os.dup(self.stream.fileno()),'rb')
            result.mapping=mmap.mmap(result.stream.fileno(),0,access=mmap.ACCESS_READ)
        return result

    @classmethod
    def open(cls,path):
        result=cls(Path(path).parent);result.stream=Path(path).open('rb')
        try:
            result.mapping=mmap.mmap(result.stream.fileno(),0,access=mmap.ACCESS_READ)
            magic,version,index=HEADER.unpack_from(result.mapping)
            if magic!=b'IDAXCAT1' or version!=1 or index<HEADER.size or index>len(result.mapping) or (len(result.mapping)-index)%16:
                raise ValueError('invalid compact catalog header')
            previous=-1
            for at in range(index,len(result.mapping),16):
                ino,offset=struct.unpack_from('<QQ',result.mapping,at)
                if ino<=previous or not HEADER.size<=offset<index:raise ValueError('invalid compact catalog index')
                row=decode(result.mapping,offset)
                if row['ino']!=ino or offset+RECORD.size+len(row['extents'])*EXTENT.size>index:raise ValueError('invalid compact catalog record')
                result.ids.append(ino);result.offsets.append(offset);previous=ino
            return result
        except BaseException:
            result.close();raise

    def close(self):
        if self.mapping:self.mapping.close();self.mapping=None
        if self.stream:self.stream.close();self.stream=None

    def __del__(self):
        self.close()

    def metrics(self):
        return dict(format_version=1,base_records=len(self.ids),delta_records=len(self.delta),
            base_bytes=len(self.mapping) if self.mapping else 0,delta_bytes=sum(map(len,self.delta.values())),
            index_bytes=(len(self.ids)+len(self.offsets))*8)


class DictRecords(dict):
    """Control experiment: identical catalog publication with unpacked records."""
    def freeze(self):pass
    def clone(self):return type(self)(self)
    def metrics(self):
        return dict(format_version=0,base_records=len(self),delta_records=0,
            base_bytes=0,delta_bytes=0,index_bytes=0)
