"""Bounded source-relative catalog batches for the existing publication ioctl."""
import ctypes as C
import struct

HEADER = struct.Struct('<8s4I')
WINDOW = struct.Struct('<5Q')
RECORD = struct.Struct('<4Q')
EXTENT = struct.Struct('<5Q')
MAX_RECORDS = 8192
MAX_DATA = 2 << 20
MAX_WINDOWS = 1024
MAX_WIRE = HEADER.size + MAX_WINDOWS*WINDOW.size + MAX_DATA
MAX_U64 = (1 << 64)-1


class Record(C.Structure):
    _fields_ = [(k, C.c_uint64) for k in ('ino','generation','size','extents','count')]


def payloads(base, coordinates):
    windows = b''.join(WINDOW.pack(index,generation,begin+shift,begin,length)
        for (source,begin,length),(index,generation,shift) in zip(base.meta['windows'],coordinates))
    for offset, length, count in base.meta['batches']:
        yield (HEADER.pack(b'IDAXRPC1',1,count,len(coordinates),length)+windows+
               base.mapping[base.base+offset:base.base+offset+length])


def decode_batch(payload):
    """Validate the complete batch before exposing any pointer to the kernel."""
    if not isinstance(payload,bytes) or not HEADER.size <= len(payload) <= MAX_WIRE:
        raise ValueError('binary catalog size')
    magic, version, count, window_count, data_size = HEADER.unpack_from(payload)
    if (magic != b'IDAXRPC1' or version != 1 or not 0 < count <= MAX_RECORDS or
            window_count > MAX_WINDOWS or data_size > MAX_DATA or
            HEADER.size+window_count*WINDOW.size+data_size != len(payload)):
        raise ValueError('binary catalog header')
    windows = [WINDOW.unpack_from(payload,HEADER.size+n*WINDOW.size) for n in range(window_count)]
    for index,generation,aperture,begin,length in windows:
        if (index >= MAX_WINDOWS or generation == 0 or length == 0 or
                (aperture | begin | length) % 4096 or
                aperture > MAX_U64-length or begin > MAX_U64-length):
            raise ValueError('binary catalog source window')
    storage = bytearray(payload)
    buffer = (C.c_ubyte*len(storage)).from_buffer(storage)
    address = C.addressof(buffer)
    records = (Record*count)()
    at = HEADER.size+window_count*WINDOW.size
    previous = 0
    extent_count = 0
    for n in range(count):
        if at+RECORD.size > len(storage): raise ValueError('truncated binary catalog record')
        ino,generation,size,extents = RECORD.unpack_from(storage,at)
        at += RECORD.size
        if (ino <= previous or ino > 0xffffffff or generation > 0xffffffff or size > (1<<63)-1 or
                extents > (len(storage)-at)//EXTENT.size):
            raise ValueError('binary catalog record bounds')
        records[n] = Record(ino,generation,size,address+at,extents)
        file_end = 0
        for _ in range(extents):
            logical,offset,length,slot,epoch = EXTENT.unpack_from(storage,at)
            if slot >= window_count or epoch != 1: raise ValueError('binary catalog source generation')
            index,live_generation,aperture,begin,span = windows[slot]
            if (not length or (logical | offset | length) % 4096 or
                    not file_end <= logical <= size or length > size-logical or
                    not begin <= offset <= begin+span or length > begin+span-offset):
                raise ValueError('binary catalog extent bounds')
            EXTENT.pack_into(storage,at,logical,aperture+offset-begin,length,index,live_generation)
            file_end = logical+length
            at += EXTENT.size
        previous = ino
        extent_count += extents
    if at != len(storage): raise ValueError('binary catalog trailing data')
    # The buffer owner lives until the synchronous ioctl finishes.
    return storage,buffer,records,extent_count
