"""Portable immutable catalog: readonly records, source windows and small deltas.

The container stores source coordinates, never process FDs or VM addresses.
The LSMT header/trailer UUID and exact metadata bytes identify each sealed layer.
"""
from bisect import bisect_left
import json
import mmap
import os
from pathlib import Path
import stat
import struct
import sys
import time
import uuid

from compact_catalog import HEADER as BASE_HEADER, RECORD, EXTENT, encode, decode

HEADER = struct.Struct('<8sIIQQ')
INDEX = struct.Struct('<QQ')
MAGIC = b'IDAXPRE1'
PAGE = 4096
SECTION = 2 << 20
MAX_RECORDS = 8192
MAX_BATCH_BYTES = 2 << 20
MAX_METADATA = 16 << 20
MAX_ARTIFACT = 1 << 30
MAX_U64 = (1 << 64) - 1


def require(value, message):
    if not value:
        raise ValueError(message)


def uint(value, limit=MAX_U64):
    return type(value) is int and 0 <= value <= limit


def source_identity(fd):
    st = os.fstat(fd)
    require(stat.S_ISREG(st.st_mode) and not st.st_mode & 0o222, 'source must be an immutable regular file')
    require(st.st_size >= 8192, 'truncated sealed source')
    head = os.pread(fd, 390, 0)
    tail = os.pread(fd, 390, st.st_size - 4096)
    magic = bytes.fromhex('4c534d5400010200657e63d29444084ca2d2c8ec4fcfae8a')
    require(head[:24] == tail[:24] == magic, 'invalid sealed source magic')
    require(struct.unpack_from('<I', head, 24)[0] == 390 and
            struct.unpack_from('<I', tail, 24)[0] == 390, 'invalid sealed source metadata size')
    require(struct.unpack_from('<I', head, 28)[0] == 3 and
            struct.unpack_from('<I', tail, 28)[0] == 6, 'source is not a sealed data layer')
    identity = head[56:93]
    require(identity == tail[56:93] and identity[36:] == b'\0', 'sealed source generation mismatch')
    parsed = uuid.UUID(identity[:36].decode('ascii'))
    require(parsed.int != 0, 'missing sealed source generation')
    index, count, image_bytes = struct.unpack_from('<3Q', tail, 32)
    require(index >= PAGE and index <= st.st_size - PAGE and
            count <= (st.st_size - PAGE - index) // 16, 'source index exceeds layer')
    require(image_bytes == struct.unpack_from('<Q', head, 48)[0], 'source image size mismatch')
    return dict(bytes=st.st_size, generation=str(parsed), header=head.hex(), trailer=tail.hex())


def policy(args):
    from native_catalog import TAIL_READ_ENABLED,TAIL_FULL_PAGE_FILES
    value=dict(min_native_bytes=args.min_native_bytes, descriptors=args.descriptors,
                source_policy=args.source_policy, dense_hint_bytes=args.dense_hint_bytes,
                hint_cache=args.hint_cache,binding_layout=getattr(args,'source_bindings','windows'))
    if getattr(args,'tail_read',TAIL_READ_ENABLED):value['tail_read']=True
    if value.get('tail_read') and getattr(args,'tail_full_page_files',TAIL_FULL_PAGE_FILES):
        value['tail_full_page_files']=True
    return value


class CompileBindings:
    """Resolve once with the existing resolver, in source-relative coordinates."""
    def __init__(self, backend, paths):
        self.backend = backend
        self.manager = type('Manager', (), {})()
        self.manager.bindings = []
        self.guest = self
        self.sources = []
        self.paths = [Path(p) for p in paths]
        self.identities = []
        self.local = []
        for p in self.paths:
            with p.open('rb') as stream:
                self.identities.append(source_identity(stream.fileno()))
                st = os.fstat(stream.fileno())
                self.local.append((st.st_dev, st.st_ino))

    def bind_ranges(self, source, fd, runs):
        key = (source['device'], source['inode'])
        ordinal = self.local.index(key)
        require(source_identity(fd) == self.identities[ordinal], 'offline source changed')
        spans = []
        for row in sorted(runs, key=lambda r: r['file_offset']):
            begin = row['file_offset'] // SECTION * SECTION
            end = min((row['file_offset'] + row['length'] + SECTION - 1) // SECTION * SECTION,
                      source['bytes'] // PAGE * PAGE)
            if spans and begin <= spans[-1][1]:
                spans[-1][1] = max(end, spans[-1][1])
            else:
                spans.append([begin, end])
        for begin, end in spans:
            self.manager.bindings.append(dict(index=len(self.manager.bindings), generation=1,
                offset=begin, length=end-begin, **{'file-offset': begin},
                device=key[0], inode=key[1], source=ordinal))

    def coordinate(self, source, offset, length):
        for b in self.manager.bindings:
            if (b['device'], b['inode']) == (source['device'], source['inode']) and b['offset'] <= offset and offset+length <= b['offset']+b['length']:
                return b['index'], 1, offset
        raise ValueError('unbound offline source range')

    def call(self, operation, **request):
        require(operation == 'catalog-publish', 'unexpected offline guest command')
        return dict(files=len(request['files']))


def compile_catalog(path, backend, layouts, image_bytes, paths, configuration, *, omit_empty=False, raw=None):
    from native_catalog import NativeCatalog
    from compact_catalog import CompactRecords
    started = time.perf_counter_ns()
    bindings = CompileBindings(backend, paths)
    catalog = NativeCatalog(bindings)
    # A temporary file holds offline scratch; only the final container is kept.
    catalog.records = CompactRecords()
    catalog.min_native_bytes = configuration['min_native_bytes']
    catalog.tail_read = configuration.get('tail_read',False)
    catalog.tail_full_page_files = configuration.get('tail_full_page_files',False)
    catalog.seed_mode = configuration['descriptors']
    result = catalog.publish(layouts, image_bytes)
    records = catalog.records
    original_windows = [[b['source'],b['file-offset'],b['length']] for b in bindings.manager.bindings]
    windows = original_windows
    slots = list(range(len(windows)))
    if configuration.get('binding_layout','windows') == 'envelope':
        # One virtual source envelope per immutable layer. File extents and
        # trained registration still authorize exactly the original pages.
        windows = []
        for source in sorted({r[0] for r in original_windows}):
            spans = [r for r in original_windows if r[0] == source]
            begin = min(r[1] for r in spans)
            end = max(r[1]+r[2] for r in spans)
            windows.append([source,begin,end-begin])
        slots = [next(n for n,r in enumerate(windows) if r[0] == old[0]) for old in original_windows]
    omitted = 0
    if omit_empty or windows != original_windows:
        selected = CompactRecords()
        for ino in records.ids:
            row = records[ino]
            if row['extents'] or not omit_empty:
                for extent in row['extents']: extent['binding'] = slots[extent['binding']]
                selected[ino] = row
            else:
                omitted += 1
        selected.freeze()
        records = selected
    batches = []
    start = BASE_HEADER.size
    count = 0
    for n, offset in enumerate(records.offsets):
        end = records.offsets[n+1] if n+1 < len(records.offsets) else BASE_HEADER.unpack_from(records.mapping)[2]
        require(end-offset <= MAX_BATCH_BYTES, 'one catalog record exceeds the binary batch limit')
        if count and (count == MAX_RECORDS or end-start > MAX_BATCH_BYTES):
            batches.append([start, offset-start, count])
            start, count = offset, 0
        count += 1
    if count:
        batches.append([start, end-start, count])
    sections = {}
    for (slot,epoch,section),count in catalog.sections.items():
        key = (slots[slot],epoch,section)
        sections[key] = sections.get(key,0)+count
    from native_memory import merge_ranges
    dense = merge_ranges([dict(row,index=slots[row['index']]) for row in catalog.dense_ranges])
    meta = dict(image_bytes=image_bytes, artifact_generation=str(uuid.uuid4()),
        policy=configuration, sources=bindings.identities,
        windows=windows,
        sections=[[*key, value] for key, value in sorted(sections.items())],
        seed_sections=sorted({(slots[slot],epoch,section) for slot,epoch,section in catalog.seed_sections}),
        dense_ranges=dense, trained_inodes=sorted(catalog.trained_inodes),
        records=len(records.ids), batches=batches, omitted_empty=omitted,
        metrics={key: result[key] for key in ('minimum_native_bytes','small_files','small_file_bytes','trained_small_files')})
    metadata = json.dumps(meta, separators=(',', ':')).encode()
    require(len(metadata) <= MAX_METADATA, 'prepared metadata exceeds limit')
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.pending')
    created = False
    try:
        with temporary.open('xb') as stream:
            created = True
            stream.write(HEADER.pack(MAGIC, 1, int(catalog.tail_read), len(metadata), len(records.mapping)))
            stream.write(metadata)
            stream.write(records.mapping)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o444)
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
        compiled_ns = time.perf_counter_ns()-started
        verification = verify_catalog(path, configuration, image_bytes, catalog, layouts, paths, raw)
    finally:
        if created and temporary.exists(): temporary.unlink()
        records.close()
        if records is not catalog.records: catalog.records.close()
    return dict(elapsed_ns=time.perf_counter_ns()-started, compile_ns=compiled_ns, verification=verification, bytes=path.stat().st_size,
                source_queries=(image_bytes+(256<<20)-1)//(256<<20), record_encodes=len(layouts),
                artifact_generation=meta['artifact_generation'], records=meta['records'],
                omitted_empty=omitted, sources=len(meta['sources']), windows=len(meta['windows']),
                batches=len(batches), legacy=result)


def verify_catalog(path, configuration, image_bytes, original, layouts, paths, raw=None):
    started = time.perf_counter_ns()
    base = PreparedCatalog(path, configuration, image_bytes)
    view = PreparedRecords(base, [(i,1,0) for i in range(len(base.meta['windows']))])
    fds = []
    compared = 0
    try:
        fds = base.associate(paths)
        image = os.open(raw, os.O_RDONLY) if raw is not None else None
        try:
            for layout in layouts:
                old = original.records[layout['ino']]
                new = view.get(layout['ino'])
                if new is None:
                    require(base.meta['omitted_empty'] and not old['extents'], 'missing prepared record')
                    continue
                def canonical(row, source_for_slot):
                    return dict(row,extents=[dict(e,binding=source_for_slot(e['binding'])) for e in row['extents']])
                old_source=lambda slot:original.bindings.manager.bindings[slot]['source']
                new_source=lambda slot:base.meta['windows'][slot][0]
                require(canonical(old,old_source) == canonical(new,new_source), 'prepared record differs from legacy resolution')
                if image is None: continue
                for extent in new['extents']:
                    slot = base.meta['windows'][extent['binding']][0]
                    # Each resolved extent is wholly inside one FIEMAP run.
                    disk = next(e for e in layout['extents'] if e['logical'] <= extent['logical'] and
                                extent['logical']+extent['length'] <= e['logical']+e['length'])
                    physical = disk['physical']+extent['logical']-disk['logical']
                    for offset in range(0, extent['length'], MAX_BATCH_BYTES):
                        count = min(MAX_BATCH_BYTES, extent['length']-offset)
                        a = os.pread(image, count, physical+offset)
                        b = os.pread(fds[slot], count, extent['offset']+offset)
                        require(len(a) == len(b) == count and a == b, 'prepared source bytes differ from image')
                        compared += count
        finally:
            if image is not None: os.close(image)
        from native_memory import merge_ranges
        def counts(rows,source):
            result={}
            for slot,epoch,section,count in rows:
                key=(source(slot),epoch,section);result[key]=result.get(key,0)+count
            return result
        def dense(rows,source):return merge_ranges([dict(r,index=source(r['index'])) for r in rows])
        old_source=lambda slot:original.bindings.manager.bindings[slot]['source']
        new_source=lambda slot:base.meta['windows'][slot][0]
        require(counts(base.meta['sections'],new_source) == counts([(*k,v) for k,v in original.sections.items()],old_source) and
                {(new_source(s),g,n) for s,g,n in base.meta['seed_sections']} == {(old_source(s),g,n) for s,g,n in original.seed_sections} and
                dense(base.meta['dense_ranges'],new_source) == dense(original.dense_ranges,old_source) and
                {tuple(r) for r in base.meta['trained_inodes']} == original.trained_inodes,
                'prepared training/range mismatch')
        return dict(records=len(layouts), fields_and_ranges_equal=True, byte_equal=True,
                    compared_source_bytes=compared, first_load_ns=base.load_ns,
                    elapsed_ns=time.perf_counter_ns()-started)
    finally:
        for fd in fds: os.close(fd)
        base.close()


class PreparedCatalog:
    def __init__(self, path, configuration, image_bytes):
        self.path = Path(path)
        self.stream = self.mapping = None
        self.index_keys = None
        started = time.perf_counter_ns()
        try:
            self.stream = self.path.open('rb')
            attributes = os.fstat(self.stream.fileno())
            require(stat.S_ISREG(attributes.st_mode) and not attributes.st_mode & 0o222,
                    'prepared catalog must be immutable')
            size = attributes.st_size
            require(HEADER.size <= size <= MAX_ARTIFACT, 'invalid prepared catalog size')
            self.mapping = mmap.mmap(self.stream.fileno(), 0, access=mmap.ACCESS_READ)
            magic, version, flags, metadata_size, base_size = HEADER.unpack_from(self.mapping)
            require(magic == MAGIC and version == 1 and flags in (0,1), 'prepared catalog version')
            require(metadata_size <= MAX_METADATA and base_size >= BASE_HEADER.size and
                    HEADER.size+metadata_size+base_size == size, 'prepared catalog lengths')
            self.base = HEADER.size+metadata_size
            self.meta = json.loads(self.mapping[HEADER.size:self.base])
            require(flags == int(self.meta['policy'].get('tail_read',False)), 'prepared tail policy')
            require(self.meta['policy'] == configuration, 'prepared catalog policy mismatch')
            require(self.meta['image_bytes'] == image_bytes, 'prepared catalog image mismatch')
            require(str(uuid.UUID(self.meta['artifact_generation'])) == self.meta['artifact_generation'], 'artifact generation')
            base_magic, base_version, index = BASE_HEADER.unpack_from(self.mapping, self.base)
            require(base_magic == b'IDAXCAT1' and base_version == 1 and
                    BASE_HEADER.size <= index <= base_size, 'prepared record header')
            self.count = self.meta['records']
            require(uint(self.count) and self.count <= (base_size-index)//INDEX.size and
                    index+self.count*INDEX.size == base_size, 'prepared index count')
            self.index = self.base+index
            self.validate()
            self.validated_identity = self.file_identity(attributes)
            if sys.byteorder=='little':
                self.index_keys=memoryview(self.mapping)[self.index:].cast('Q')[::2]
            self.load_ns = time.perf_counter_ns()-started
        except BaseException:
            self.close()
            raise

    def validate(self):
        m = self.meta
        sources, windows = m['sources'], m['windows']
        require(isinstance(sources, list) and 0 < len(sources) <= 1024 and
                isinstance(windows, list) and len(windows) <= 1024, 'prepared source/window count')
        for source in sources:
            require(uint(source['bytes']) and source['bytes'] >= 8192 and
                    len(bytes.fromhex(source['header'])) == len(bytes.fromhex(source['trailer'])) == 390,
                    'prepared source identity')
        for source, begin, length in windows:
            require(uint(source, len(sources)-1) and uint(begin) and uint(length) and length > 0 and
                    (begin | length) % PAGE == 0 and begin <= sources[source]['bytes'] and
                    length <= sources[source]['bytes']-begin, 'prepared source window')
        native=sys.modules.get('catalog_native')
        if native is None and self.count>=256:
            import catalog_native as native
        library=native.codec(load=self.count>=256) if native is not None else None
        if library is not None:
            batches=m['batches']
            require(isinstance(batches,list) and len(batches)<=self.count and
                    all(isinstance(row,list) and len(row)==3 and all(uint(v) for v in row) for row in batches),
                    'prepared batch index bounds')
            require(native.validate(library,self.mapping,self.base,self.index,self.count,windows,batches)==0,
                    'prepared record/index/extent validation')
        else:
            previous, end = 0, self.base+BASE_HEADER.size
            actual_batches = []
            batch_start, batch_count = end, 0
            for n in range(self.count):
                ino, offset = INDEX.unpack_from(self.mapping, self.index+n*INDEX.size)
                offset += self.base
                require(previous < ino <= 0xffffffff and offset == end and offset+RECORD.size <= self.index, 'prepared inode index')
                key, generation, size, count = RECORD.unpack_from(self.mapping, offset)
                require(key == ino and generation <= 0xffffffff and size <= (1<<63)-1 and
                        count <= (self.index-offset-RECORD.size)//EXTENT.size, 'prepared record bounds')
                end = offset+RECORD.size+count*EXTENT.size
                require(end-offset <= MAX_BATCH_BYTES, 'prepared record exceeds batch')
                file_end = 0
                coverage=(size+PAGE-1)//PAGE*PAGE if m['policy'].get('tail_read') else size
                for at in range(offset+RECORD.size, end, EXTENT.size):
                    logical, source_offset, length, slot, epoch = EXTENT.unpack_from(self.mapping, at)
                    require(slot < len(windows) and epoch == 1, 'prepared source generation')
                    _, begin, span = windows[slot]
                    require(length > 0 and (logical | source_offset | length) % PAGE == 0 and
                            file_end <= logical <= size and length <= coverage-logical and
                            begin <= source_offset <= begin+span and length <= begin+span-source_offset,
                            'prepared extent bounds')
                    file_end = logical+length
                if batch_count and (batch_count == MAX_RECORDS or end-batch_start > MAX_BATCH_BYTES):
                    actual_batches.append([batch_start-self.base, offset-batch_start, batch_count])
                    batch_start, batch_count = offset, 0
                batch_count += 1
                previous = ino
            require(end == self.index, 'prepared records have trailing bytes')
            if batch_count: actual_batches.append([batch_start-self.base, end-batch_start, batch_count])
            require(actual_batches == m['batches'], 'prepared batch index mismatch')
        seen = set()
        for slot, epoch, section, count in m['sections']:
            require(uint(slot, len(windows)-1) and epoch == 1 and uint(section) and uint(count) and
                    0 < count <= self.count+m['omitted_empty'], 'prepared section count')
            _, begin, span = windows[slot]
            require(section*SECTION < begin+span and (section+1)*SECTION > begin and
                    (slot, epoch, section) not in seen, 'prepared section window')
            seen.add((slot, epoch, section))
        require(all(tuple(row) in seen for row in m['seed_sections']), 'prepared training sections')
        for row in m['dense_ranges']:
            slot, epoch, offset, length = (row[k] for k in ('index','generation','offset','length'))
            require(uint(slot, len(windows)-1) and epoch == 1 and uint(offset) and uint(length) and
                    length > 0 and (offset | length) % SECTION == 0, 'prepared dense range')
            _, begin, span = windows[slot]
            require(begin <= offset <= begin+span and length <= begin+span-offset, 'prepared density window')
        require(all(len(row) == 2 and uint(row[0], 0xffffffff) and uint(row[1], 0xffffffff)
                    for row in m['trained_inodes']), 'prepared trained inode')

    @staticmethod
    def file_identity(attributes):
        return (attributes.st_dev, attributes.st_ino, attributes.st_size,
                attributes.st_mtime_ns, attributes.st_ctime_ns, attributes.st_mode)

    def verify_reuse(self, path, configuration, image_bytes, generation):
        """Reuse an already validated, still-live immutable artifact in this process.

        A different inode, in-place change, writable mode or closed mapping must
        not inherit validation merely because the path or artifact UUID matches.
        The owner keeps the base open until all restored catalogs are retired.
        """
        require(self.stream is not None and not self.stream.closed and self.mapping is not None,
                'prepared reuse requires a live base')
        require(self.file_identity(os.fstat(self.stream.fileno())) == self.validated_identity and
                self.file_identity(os.stat(path)) == self.validated_identity,
                'prepared reuse identity changed')
        require(self.meta['policy'] == configuration and self.meta['image_bytes'] == image_bytes and
                self.meta['artifact_generation'] == generation, 'prepared reuse snapshot mismatch')

    def associate(self, paths):
        require(len(paths) == len(self.meta['sources']), 'prepared source layer count')
        opened = []
        try:
            for path, expected in zip(paths, self.meta['sources']):
                fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
                opened.append(fd)
                require(source_identity(fd) == expected, 'prepared sealed source identity mismatch')
            return opened
        except BaseException:
            for fd in opened: os.close(fd)
            raise

    def bind(self, bindings, paths):
        started = time.perf_counter_ns()
        fds = self.associate(paths)
        associated = time.perf_counter_ns()
        coordinates = []
        previous = {(b['index'],b['generation']) for b in bindings.manager.bindings}
        try:
            for ordinal, fd in enumerate(fds):
                st = os.fstat(fd)
                source = dict(device=st.st_dev, inode=st.st_ino, bytes=st.st_size)
                spans = [dict(file_offset=b, length=l) for s,b,l in self.meta['windows'] if s == ordinal]
                if spans: bindings.bind_ranges(source, fd, spans)
            for ordinal, begin, length in self.meta['windows']:
                st = os.fstat(fds[ordinal])
                coordinate = bindings.coordinate(dict(device=st.st_dev, inode=st.st_ino), begin, length)
                require(coordinate is not None, 'prepared window has no runtime binding')
                index, generation, offset = coordinate
                coordinates.append((index, generation, offset-begin))
        except BaseException:
            manager=bindings.manager
            if hasattr(manager,'_refresh'):
                manager._refresh()
                for row in list(manager.bindings):
                    if (row['index'],row['generation']) not in previous:
                        require(row['refs']==0,'failed startup binding still referenced')
                        manager.unbind(row)
            raise
        finally:
            for fd in fds: os.close(fd)
        return coordinates, dict(source_association_ns=associated-started,
                                  binding_ns=time.perf_counter_ns()-associated)

    def find(self, ino):
        if self.index_keys is not None:
            at=bisect_left(self.index_keys,ino)
            if at<self.count and self.index_keys[at]==ino:
                return self.base+INDEX.unpack_from(self.mapping,self.index+at*INDEX.size)[1]
            return None
        lo, hi = 0, self.count
        while lo < hi:
            mid = (lo+hi)//2
            key, offset = INDEX.unpack_from(self.mapping, self.index+mid*INDEX.size)
            if key < ino: lo = mid+1
            else: hi = mid
        if lo < self.count:
            key, offset = INDEX.unpack_from(self.mapping, self.index+lo*INDEX.size)
            if key == ino: return self.base+offset
        return None

    def close(self):
        if self.index_keys is not None:self.index_keys.release();self.index_keys=None
        if self.mapping is not None: self.mapping.close(); self.mapping = None
        if self.stream is not None: self.stream.close(); self.stream = None

    def __del__(self):
        self.close()


class PreparedRecords:
    def __init__(self, base, coordinates):
        self.base, self.coordinates = base, coordinates
        self.delta = {}

    def __contains__(self, ino):
        return ino in self.delta or self.base.find(ino) is not None

    def get(self, ino, default=None):
        if ino in self.delta: return decode(self.delta[ino])
        at = self.base.find(ino)
        if at is None: return default
        row = decode(self.base.mapping, at)
        for e in row['extents']:
            index, generation, shift = self.coordinates[e['binding']]
            e.update(binding=index, generation=generation, offset=e['offset']+shift)
        return row

    def __getitem__(self, ino):
        value = self.get(ino)
        if value is None: raise KeyError(ino)
        return value

    def identity(self,ino,with_count=False):
        if ino in self.delta:data,at=self.delta[ino],0
        else:
            at=self.base.find(ino)
            if at is None:return None
            data=self.base.mapping
        key,generation,size,count=RECORD.unpack_from(data,at)
        value=dict(ino=key,generation=generation,size=size)
        if with_count:value['extent_count']=count
        return value

    def identities(self,rows):
        from catalog_native import codec,identity_sizes
        library=codec()
        if library is None or not hasattr(library,'idax_catalog_identities'):
            return [value for row in rows if (value:=self.identity(row['ino'])) is not None
                    and value['generation']==row['generation']]
        sizes=identity_sizes(library,self.base,rows)
        result=[]
        for row,size in zip(rows,sizes):
            if row['ino'] in self.delta:
                value=self.identity(row['ino'])
                size=value['size'] if value['generation']==row['generation'] else None
            if size is not None:result.append(dict(ino=row['ino'],generation=row['generation'],size=size))
        return result

    def __setitem__(self, ino, row):
        require(ino == row['ino'], 'catalog inode mismatch')
        self.delta[ino] = encode(row)

    def freeze(self):
        pass

    def clone(self):
        result = type(self)(self.base, self.coordinates)
        result.delta = self.delta.copy()
        return result

    def close(self):
        self.base = None

    def metrics(self):
        return dict(format_version=2, base_records=self.base.count, delta_records=len(self.delta),
                    base_bytes=len(self.base.mapping), delta_bytes=sum(map(len,self.delta.values())),
                    index_bytes=self.base.count*INDEX.size, index_storage='readonly mapping',
                    artifact_generation=self.base.meta['artifact_generation'], path=str(self.base.path))
