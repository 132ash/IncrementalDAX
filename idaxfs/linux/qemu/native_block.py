"""Associate immutable block roots; file layout and tree lookup stay in guest."""
import json
import os
from pathlib import Path
import time
from native import source_request
from native_catalog import NativeCatalog


class BlockCatalog(NativeCatalog):
    def __init__(self, bindings):
        super().__init__(bindings)
        self.range_query = True
        self.block_state = None
        self.root_uncertain = False

    def retain_root(self):
        backend=self.bindings.backend
        if getattr(backend,'block_gc',None):
            backend.block_gc.retain_guest(backend.directory/'image.json',self.block_state['path'])

    def associate(self, initial=False):
        started = time.perf_counter_ns()
        guest = self.bindings.guest
        if initial:
            guest.call('catalog-publish', files=[])
        cursor = mutable_cursor = 0
        generation = None
        batches = resources = 0
        state = None
        coordinates = []
        self.root_uncertain = True
        self.bindings.manager._refresh()
        try:
            while True:
                request = dict(operation='block-root', cursor=cursor, mutable_cursor=mutable_cursor)
                if generation is not None:request['generation'] = generation
                result, fds = source_request(self.bindings.backend, **request)
                try:
                    root = result['root']
                    if generation is None:
                        generation = root['generation']
                        state = dict(root=root, path=result['path'], minimum=self.min_native_bytes,
                                     mutable_count=result['mutable_count'])
                        guest.call('catalog-block-root', action='begin', root=root,
                            minimum=max(self.min_native_bytes,4096 if self.tail_full_page_files else 0),
                            mutable_count=result['mutable_count'])
                    rows = []
                    for source, fd in zip(result['sources'], fds):
                        length = source['bytes']//4096*4096
                        if (source['kind']=='body' and
                            getattr(guest,'lightweight_features',{}).get('incremental_sharing') is False and
                            (source['device'],source['inode'])!=self.bindings.backend.base_identity):
                            rows.append(dict(kind=2,slot=source['slot'],offset=0,length=0,binding=0,generation=0))
                            continue
                        self.bindings.bind_ranges(source, fd, [dict(file_offset=0, length=length)])
                        index, epoch, offset = self.bindings.coordinate(source, 0, length)
                        rows.append(dict(kind=0 if source['kind']=='body' else 1,
                            slot=source['slot'], offset=offset, length=length,
                            binding=index, generation=epoch))
                        coordinates.append([index,epoch])
                    if rows:
                        guest.call('catalog-block-root', action='sources', rows=rows)
                        resources += len(rows)
                    if result['mutable']:
                        guest.call('catalog-block-root', action='mutable', rows=result['mutable'])
                    batches += 1
                    new = result['cursor'], result['mutable_cursor']
                    if result['complete'] and result['mutable_complete']:break
                    if new <= (cursor, mutable_cursor):raise ValueError('block root cursor did not advance')
                    cursor, mutable_cursor = new
                finally:
                    for fd in fds:os.close(fd)
            installed = guest.call('catalog-block-root', action='commit', resources=resources)
            self.block_state = state
            self.block_state['bindings'] = coordinates
            self.retain_root()
            self.root_uncertain = False
        except BaseException:
            guest.call('catalog-block-root', action='abort')
            raise
        return dict(files=0, base_record_encodes=0, base_record_decodes=0,
            batches=batches, resources=resources, generation=generation,
            publication_ns=time.perf_counter_ns()-started, publish=installed,
            storage=self.records.metrics(), source_queries=0)

    def checkpoint_update(self):
        # A metadata-only disk checkpoint leaves every file byte and layout
        # unchanged. Keep the guest's immutable lookup root and its leases;
        # the disk checkpoint still persists the complete new block root.
        if (self.block_state and not self.root_uncertain and
            self.block_state.get('mutable_count',1)==0):
            started=time.perf_counter_ns()
            dirty=self.bindings.guest.call('catalog-block-dirty')
            if not dirty['dirty']:
                return dict(files=0,base_record_encodes=0,base_record_decodes=0,batches=0,
                    generation=self.block_state['root']['generation'],source_queries=0,
                    retained_clean_root=True,publication_ns=time.perf_counter_ns()-started,
                    storage=self.records.metrics())
        return self.associate()

    def audit_file(self, name):
        self.bindings.manager._refresh()
        layouts=self.bindings.guest.call('catalog-layouts',files=[name])['files']
        rows,_=self.resolve(layouts)
        return next(iter(rows))

    def all_bindings_referenced(self):
        if not self.block_state or self.root_uncertain:return False
        live={tuple(row) for row in self.block_state.get('bindings',[])}
        return all((b['index'],b['generation']) in live for b in self.bindings.manager.bindings)

    def fork(self, bindings):
        result = type(self)(bindings)
        result.block_state = self.block_state
        result.min_native_bytes = self.min_native_bytes
        result.retain_root()
        return result

    def save_prepared_state(self, path):
        path = Path(path)
        value = dict(version=2, kind='block', state=self.block_state)
        with path.open('x') as stream:
            json.dump(value, stream, separators=(',',':'))
            stream.flush();os.fsync(stream.fileno())
        return dict(path=str(path), bytes=path.stat().st_size, delta_records=0,
            block_generation=self.block_state['root']['generation'])

    @classmethod
    def restore_state(cls, bindings, value):
        state = value['state']
        result = cls(bindings)
        result.block_state = state
        result.min_native_bytes = state['minimum']
        result.retain_root()
        result.restore_metrics = dict(base_reused=True, base_records=0, delta_records=0,
            block_generation=state['root']['generation'])
        return result
