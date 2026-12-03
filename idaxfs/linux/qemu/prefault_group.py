"""Bounded source preparation shared only by children of one restore group."""
import fcntl
import os
import struct

HEADER = struct.Struct('<8sII')
ENTRY = struct.Struct('<9Q')
LIMIT = 32768
HUGE = 2 << 20


class PrefaultGroup:
    def __init__(self, record):
        from native_memory import merge_ranges, range_memfd
        bindings = {b['index']: b for b in record['bindings']}
        adaptive = record.get('source_policy', {}).get('enabled', False)
        linear=[];aliases=[]
        for row in record.get('hot_ranges', []):
            b=bindings[row['index']]
            (linear if b['offset']<=row['offset'] and
             row['offset']+row['length']<=b['offset']+b['length'] else aliases).append(row)
        self.parent_ranges = merge_ranges(linear, gap=64 << 10)
        self.ranges = self.parent_ranges+merge_ranges(aliases)
        self.original_bytes = sum(r['length'] for r in merge_ranges(record.get('hot_ranges', [])))
        entries = []
        for row in self.ranges:
            b = bindings[row['index']]
            if not (b['offset']<=row['offset'] and
                    row['offset']+row['length']<=b['offset']+b['length']):
                # QEMU verifies each constituent span against the restored
                # window tree and prepares the corresponding original offsets.
                entries.append((3,b['index'],b['generation'],row['offset'],row['length'],
                    b['device'],b['inode'],0,0))
                if len(entries)>LIMIT:
                    self.fd=None;self.size=0;return
                continue
            def add(kind, offset, length):
                entries.append((kind, b['index'], b['generation'], offset, length,
                    b['device'], b['inode'], b['file-offset']+offset-b['offset'], 0))
            offset, length = row['offset'], row['length']
            # Even one cold page is an eventual EPT request. Queue it with
            # the group so KVM does not start its I/O synchronously later.
            add(1, offset, length)
            if len(entries) > LIMIT:
                self.fd = None
                self.size = 0
                return
            if length < 256 << 10:
                continue
            start = max(offset//HUGE*HUGE, (b['offset']+HUGE-1)//HUGE*HUGE)
            end = min((offset+length+HUGE-1)//HUGE*HUGE, (b['offset']+b['length'])//HUGE*HUGE)
            if adaptive:
                start = max(start, (offset+HUGE-1)//HUGE*HUGE)
                end = min(end, (offset+length)//HUGE*HUGE)
            if len(entries)+max(0,(end-start)//HUGE) > LIMIT:
                self.fd = None
                self.size = 0
                return
            for address in range(start, end, HUGE):
                add(2, address, HUGE)
            if len(entries) > LIMIT:
                self.fd = None
                self.size = 0
                return
        ordered = []
        for entry in sorted(entries):
            if not ordered or entry != ordered[-1]:
                ordered.append(entry)
        self.entries = ordered
        self.size = HEADER.size+ENTRY.size*len(ordered)
        self.fd = range_memfd('idax-restore-group')
        try:
            data = bytearray(self.size)
            HEADER.pack_into(data, 0, b'IDAXSRC1', 1, len(ordered))
            for n, entry in enumerate(ordered):
                ENTRY.pack_into(data, HEADER.size+n*ENTRY.size, *entry)
            view = memoryview(data)
            while view:
                count = os.write(self.fd, view)
                if count <= 0:
                    raise OSError('short source preparation state write')
                view = view[count:]
            fcntl.fcntl(self.fd, getattr(fcntl,'F_ADD_SEALS',1033), 1 | 2 | 4)
        except BaseException:
            self.close()
            raise

    def report(self):
        if self.fd is None:
            return dict(enabled=False, bytes=0, reason='entry limit')
        data = os.pread(self.fd,self.size,0)
        entries = [ENTRY.unpack_from(data,HEADER.size+n*ENTRY.size) for n in range(len(self.entries))]
        assert all(a[:-1]==b[:-1] and b[-1] in (0,1) for a,b in zip(self.entries,entries))
        return dict(enabled=True,bytes=self.size,entries=len(entries),
            readahead_completed=sum(e[0]==1 and e[-1]==1 for e in entries),
            alias_readahead_completed=sum(e[0]==3 and e[-1]==1 for e in entries),
            collapse_completed=sum(e[0]==2 and e[-1]==1 for e in entries))

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.entries = []
