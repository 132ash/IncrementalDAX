"""Precomputed inode catalog, incremental publication and fanout preparation."""
from bisect import bisect_right
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import time
from pathlib import Path
from native import sources
from compact_catalog import CompactRecords
from native_memory import merge_ranges

_feature_file=Path(__file__).with_name('lightweight-features.json')
BLOCK_INDEX_ENABLED=(__import__('json').loads(_feature_file.read_text()).get('block_index',False)
                     if _feature_file.exists() else False)
RANGE_QUERY_ENABLED=(__import__('json').loads(_feature_file.read_text()).get('range_query',True)
                     if _feature_file.exists() else True)
TAIL_READ_ENABLED=(__import__('json').loads(_feature_file.read_text()).get('tail_read',False)
                     if _feature_file.exists() else False)
TAIL_FULL_PAGE_FILES=(__import__('json').loads(_feature_file.read_text()).get('tail_full_page_files',False)
                     if _feature_file.exists() else False)

class NativeCatalog:
    def __init__(self, bindings):
        self.bindings=bindings
        self.records=CompactRecords(getattr(bindings.backend, "directory", None))
        self.sections={}
        self.range_query=False
        self.tail_read=TAIL_READ_ENABLED
        self.tail_full_page_files=TAIL_FULL_PAGE_FILES
        self.seed_mode="full";self.seed_sections=set();self.dense_ranges=[];self.min_native_bytes=0;self.trained_inodes=set()

    def fork(self,bindings):
        result=type(self)(bindings)
        result.records=self.records.clone();result.sections=self.sections.copy()
        result.range_query=self.range_query
        result.tail_read=self.tail_read
        result.tail_full_page_files=self.tail_full_page_files
        result.seed_mode=self.seed_mode;result.seed_sections=self.seed_sections.copy();result.dense_ranges=self.dense_ranges.copy();result.min_native_bytes=self.min_native_bytes;result.trained_inodes=self.trained_inodes.copy()
        return result

    @contextmanager
    def frozen(self):
        if getattr(self,'_frozen_context',False):raise RuntimeError('nested catalog freeze context')
        self._frozen_context=True;self._frozen_identities=None
        try:yield
        finally:
            self._frozen_identities=None;self._frozen_context=False

    def should_share(self, row):
        return row['size']>=self.min_native_bytes or (row['ino'],row['generation']) in self.trained_inodes

    def eligibility_request(self):
        trained=sorted(ino<<32|generation for ino,generation in self.trained_inodes)
        return dict(minimum=self.min_native_bytes if len(trained)<=8192 else 0,
            trained=trained if len(trained)<=8192 else [])

    def all_bindings_referenced(self):
        """A completed frozen publication owns one device reference per binding."""
        live={(index,generation) for (index,generation,section),count in self.sections.items() if count>0}
        return all((b['index'],b['generation']) in live for b in self.bindings.manager.bindings)

    def save_prepared_state(self, path):
        import json
        from pathlib import Path
        from prepared_catalog import PreparedRecords
        if not isinstance(self.records,PreparedRecords):return None
        base=self.records.base
        value=dict(version=1,base=str(base.path),artifact_generation=base.meta['artifact_generation'],
            range_query=self.range_query,
            image_bytes=base.meta['image_bytes'],policy=base.meta['policy'],coordinates=self.records.coordinates,
            delta=[(ino,data.hex()) for ino,data in sorted(self.records.delta.items())],
            sections=[[*key,count] for key,count in sorted(self.sections.items())],
            seed_sections=sorted(self.seed_sections),dense_ranges=self.dense_ranges,
            trained_inodes=sorted(self.trained_inodes),seed_mode=self.seed_mode,min_native_bytes=self.min_native_bytes)
        path=Path(path)
        with path.open('x') as stream:
            stream.write(json.dumps(value,separators=(',',':')));stream.flush();os.fsync(stream.fileno())
        return dict(path=str(path),bytes=path.stat().st_size,base_generation=value['artifact_generation'],
                    delta_records=len(self.records.delta))

    @classmethod
    def restore_prepared_state(cls,bindings,path,*,base=None):
        import json
        from pathlib import Path
        from compact_catalog import decode,encode
        from prepared_catalog import PreparedCatalog,PreparedRecords,require
        started=time.perf_counter_ns()
        value=json.loads(Path(path).read_text())
        if value.get('version')==2 and value.get('kind')=='block':
            from native_block import BlockCatalog
            return BlockCatalog.restore_state(bindings,value)
        require(value['version']==1,'catalog snapshot version')
        parsed=time.perf_counter_ns()
        borrowed=base is not None
        if borrowed:
            base.verify_reuse(value['base'],value['policy'],value['image_bytes'],value['artifact_generation'])
        else:
            base=PreparedCatalog(value['base'],value['policy'],value['image_bytes'])
        base_ready=time.perf_counter_ns()
        try:
            require(base.meta['artifact_generation']==value['artifact_generation'],'catalog snapshot base generation')
            require(len(value['coordinates'])==len(base.meta['windows']),'catalog snapshot coordinates')
            for (index,generation,shift),(_,begin,length) in zip(value['coordinates'],base.meta['windows']):
                require(type(index) is int and 0<=index<1024 and type(generation) is int and generation>0 and
                        type(shift) is int and shift%(2<<20)==0 and 0<=begin+shift<(1<<64)-length,
                        'catalog snapshot coordinate bounds')
            result=cls(bindings);result.records.close()
            result.range_query=value.get('range_query',False)
            result.records=PreparedRecords(base,value['coordinates'])
            for ino,encoded in value['delta']:
                data=bytes.fromhex(encoded);row=decode(data)
                require(ino==row['ino'] and encode(row)==data and ino not in result.records.delta,'catalog snapshot delta')
                result.records.delta[ino]=data
            result.sections={tuple(row[:3]):row[3] for row in value['sections']}
            result.seed_sections={tuple(row) for row in value['seed_sections']}
            result.dense_ranges=value['dense_ranges'];result.trained_inodes={tuple(row) for row in value['trained_inodes']}
            result.seed_mode=value['seed_mode'];result.min_native_bytes=value['min_native_bytes']
            result.restore_metrics=dict(base_reused=borrowed,base_records=base.count,
                delta_records=len(result.records.delta),parse_ns=parsed-started,
                base_ns=base_ready-parsed,state_ns=time.perf_counter_ns()-base_ready,
                total_ns=time.perf_counter_ns()-started)
            return result
        except BaseException:
            if not borrowed:base.close()
            raise

    def load_prepared(self, base, paths, *, binary=False):
        from prepared_catalog import PreparedRecords, INDEX, SECTION
        started=time.perf_counter_ns()
        coordinates,metrics=base.bind(self.bindings,paths)
        self.records.close()
        self.records=PreparedRecords(base,coordinates)
        def section_key(slot,epoch,section):
            index,generation,shift=coordinates[slot]
            if shift%SECTION:raise ValueError('unaligned runtime source window')
            return index,generation,section+shift//SECTION
        self.sections={section_key(*row[:3]):row[3] for row in base.meta['sections']}
        self.seed_sections={section_key(*row) for row in base.meta['seed_sections']}
        self.trained_inodes={tuple(row) for row in base.meta['trained_inodes']}
        self.dense_ranges=[]
        for row in base.meta['dense_ranges']:
            index,generation,shift=coordinates[row['index']]
            self.dense_ranges.append(dict(index=index,generation=generation,
                offset=row['offset']+shift,length=row['length']))
        bindings={b['index']:b for b in self.bindings.manager.bindings}
        visible=[]
        for index,generation,section in self.sections:
            if self.seed_mode=='demand' or (self.seed_mode=='trained' and (index,generation,section) not in self.seed_sections):continue
            b=bindings[index];begin=max(b['offset'],section*SECTION)
            end=min(b['offset']+b['length'],(section+1)*SECTION)
            visible.append(dict(index=index,generation=generation,offset=begin,length=end-begin))
        envelopes=[];logical=0
        for e in merge_ranges(visible):
            for offset in range(e['offset'],e['offset']+e['length'],64<<20):
                length=min(64<<20,e['offset']+e['length']-offset)
                envelopes.append(dict(logical=logical,offset=offset,length=length,binding=e['index'],generation=e['generation']))
                logical+=length
        seed=dict(ino=0,generation=0,size=logical,extents=envelopes)
        linked=time.perf_counter_ns()
        batches=0
        if binary:
            from catalog_wire import payloads
            installed=self.bindings.guest.call('catalog-publish',files=[seed],eligibility=self.eligibility_request());batches+=1
            self.range_query=RANGE_QUERY_ENABLED and installed.get('range_catalog',False)
            self.eligibility_configured=True
            for payload in payloads(base,coordinates):
                installed=self.bindings.guest.call_binary('catalog-load',payload);batches+=1
        else:
            batch=[seed]
            for n in range(base.count):
                ino,_=INDEX.unpack_from(base.mapping,base.index+n*INDEX.size)
                batch.append(self.records[ino])
                if len(batch)==256:
                    installed=self.bindings.guest.call('catalog-publish',files=batch);batch=[];batches+=1
            if batch:installed=self.bindings.guest.call('catalog-publish',files=batch);batches+=1
        return dict(metrics,**base.meta['metrics'],files=base.count,batches=batches,publish=installed,
                    storage=self.records.metrics(),source_queries=0,base_record_encodes=0,
                    base_record_decodes=0 if binary else base.count,
                    association_total_ns=linked-started,publication_ns=time.perf_counter_ns()-linked,
                    omitted_empty=base.meta['omitted_empty'])

    def resolve(self, layouts, image_bytes=None):
        started=time.perf_counter_ns();groups={};runs=[]
        intervals=[(0,image_bytes)] if image_bytes else sorted((e['physical'],e['physical']+e['length']) for f in layouts if self.should_share(f) for e in f['extents'])
        merged=[]
        for start,end in intervals:
            if merged and start<=merged[-1][1]:merged[-1][1]=max(end,merged[-1][1])
            else:merged.append([start,end])
        try:
            for start,end in merged:
                for offset in range(start,end,256<<20):
                    value,fds=sources(self.bindings.backend,offset,min(256<<20,end-offset))
                    try:
                        for row in value['runs']:
                            if row['kind']!='immutable':continue
                            source=value['sources'][row['source']];key=(source['device'],source['inode'])
                            if key not in groups:groups[key]=dict(source=source,fd=os.dup(fds[row['source']]),runs=[])
                            runs.append(dict(row,key=key))
                    finally:
                        for fd in fds:os.close(fd)
            runs.sort(key=lambda r:r['logical']);starts=[r['logical'] for r in runs]
            def mapped(file):
                if not self.should_share(file):return
                if self.tail_read and self.tail_full_page_files and file['size']<4096:return
                for e in file['extents']:
                    coverage=max(0,file['size']-e['logical'])
                    coverage=(coverage+4095 if self.tail_read else coverage)//4096*4096
                    end=min(e['physical']+e['length'],e['physical']+coverage)
                    i=max(0,bisect_right(starts,e['physical'])-1)
                    while i<len(runs) and runs[i]['logical']<end:
                        r=runs[i];begin=max(e['physical'],r['logical']);stop=min(end,r['logical']+r['length'])
                        begin=(begin+4095)//4096*4096;stop=stop//4096*4096
                        if begin<stop:yield dict(logical=e['logical']+begin-e['physical'],file_offset=r['file_offset']+begin-r['logical'],length=stop-begin,key=r['key'])
                        i+=1
            for file in layouts:
                for row in mapped(file):groups[row['key']]['runs'].append((row['file_offset'],row['file_offset']+row['length']))
            resolve_ns=time.perf_counter_ns()-started;begin=time.perf_counter_ns()
            for group in groups.values():
                spans=[]
                for start,end in sorted(group.pop('runs')):
                    if spans and start<=spans[-1][1]:spans[-1][1]=max(end,spans[-1][1])
                    else:spans.append([start,end])
                if spans:self.bindings.bind_ranges(group['source'],group['fd'],[dict(file_offset=b,length=e-b) for b,e in spans])
            def records():
                for file in layouts:
                    extents=[]
                    for row in mapped(file):
                        source=groups[row['key']]['source'];index,generation,offset=self.bindings.coordinate(source,row['file_offset'],row['length'])
                        extents.append(dict(logical=row['logical'],length=row['length'],offset=offset,binding=index,generation=generation))
                    yield dict(ino=file['ino'],generation=file['generation'],size=file['size'],extents=extents)
            result=records()
            return result,dict(resolve_ns=resolve_ns,binding_ns=time.perf_counter_ns()-begin,source_files=len(groups))
        finally:
            for g in groups.values():os.close(g['fd'])

    def publish(self, layouts, image_bytes=None):
        self._frozen_identities=None
        if layouts and getattr(self,'preparation',None):self.preparation.invalidate(layouts)
        if not layouts and image_bytes is None and not getattr(self,'seed_dirty',False):
            return dict(resolve_ns=0,binding_ns=0,source_files=0,files=0,batches=0,
                publish=dict(files=0,elapsed_ns=0),storage=self.records.metrics())
        if image_bytes:self.trained_inodes.update((row['ino'],row['generation']) for row in layouts if row.get('heat'))
        records,metrics=self.resolve(layouts,image_bytes)
        metrics.update(minimum_native_bytes=self.min_native_bytes,small_files=sum(not self.should_share(row) for row in layouts),
            small_file_bytes=sum(row['size'] for row in layouts if not self.should_share(row)),
            trained_small_files=sum(row['size']<self.min_native_bytes and self.should_share(row) for row in layouts))
        bindings={b['index']:b for b in self.bindings.manager.bindings}
        def sections(record):
            return {(e['binding'],e['generation'],n)
                for e in record['extents']
                for n in range(e['offset']//(2<<20),(e['offset']+e['length']+(2<<20)-1)//(2<<20))}
        heat={row['ino']:row.get('heat',[]) for row in layouts} if image_bytes else {}
        record_ids=array("Q");count=0;trained=[];coverage_changed=False
        publication=[] if len(layouts)<=256 else None
        for r in records:
            old=self.records.get(r['ino'])
            previous=sections(old) if old else set()
            current=sections(r)
            coverage_changed |= previous != current
            for key in previous-current:
                self.sections[key]-=1
                if not self.sections[key]:del self.sections[key]
            for key in current-previous:self.sections[key]=self.sections.get(key,0)+1
            if image_bytes:
                hot=[]
                for e in r['extents']:
                    for h in heat.get(r['ino'],[]):
                        begin=max(e['logical'],h['logical']);end=min(e['logical']+e['length'],h['logical']+h['length'])
                        if begin<end:hot.append(dict(e,logical=begin,offset=e['offset']+begin-e['logical'],length=end-begin))
                self.seed_sections.update(sections(dict(extents=hot)))
                trained.extend(dict(index=e['binding'],generation=e['generation'],offset=e['offset'],length=e['length']) for e in hot)
            self.records[r['ino']]=r
            if publication is not None:publication.append(r)
            record_ids.append(r['ino']);count+=1
        if image_bytes:
            density={}
            for r in merge_ranges(trained):
                for section in range(r['offset']//(2<<20),(r['offset']+r['length']+(2<<20)-1)//(2<<20)):
                    key=(r['index'],r['generation'],section)
                    density[key]=density.get(key,0)+min(r['offset']+r['length'],(section+1)*(2<<20))-max(r['offset'],section*(2<<20))
            self.dense_ranges=merge_ranges([dict(index=i,generation=g,offset=n*(2<<20),length=2<<20)
                for (i,g,n),size in density.items() if size>=1<<20 and
                bindings[i]['offset']<=n*(2<<20) and (n+1)*(2<<20)<=bindings[i]['offset']+bindings[i]['length']])
        envelopes=[];logical=0;visible=[]
        for index,generation,section in self.sections:
            if self.seed_mode=='demand' or (self.seed_mode=='trained' and (index,generation,section) not in self.seed_sections):continue
            b=bindings[index]
            begin=max(b['offset'],section*(2<<20))
            end=min(b['offset']+b['length'],(section+1)*(2<<20))
            visible.append(dict(index=index,generation=generation,offset=begin,length=end-begin))
        visible=merge_ranges(visible)
        for e in visible:
            for offset in range(e['offset'],e['offset']+e['length'],64<<20):
                length=min(64<<20,e['offset']+e['length']-offset)
                envelopes.append(dict(logical=logical,offset=offset,length=length,binding=e['index'],generation=e['generation']))
                logical+=length
        seed=dict(ino=0,generation=0,size=logical,extents=envelopes)
        if image_bytes:self.records.freeze()
        if image_bytes or coverage_changed:self.seed_dirty=True
        batch=[seed] if getattr(self,'seed_dirty',False) else [];batches=0
        for record in publication if publication is not None else (self.records[ino] for ino in record_ids):
            batch.append(record)
            if len(batch)==256:
                installed=self.bindings.guest.call('catalog-publish',files=batch);batch=[];batches+=1
        if batch:installed=self.bindings.guest.call('catalog-publish',files=batch);batches+=1
        self.range_query=RANGE_QUERY_ENABLED and installed.get('range_catalog',self.range_query)
        self.seed_dirty=False
        return dict(metrics,publish=installed,batches=batches,files=count,storage=self.records.metrics())

    def checkpoint_update(self):
        started=time.perf_counter_ns()
        if not getattr(self,'eligibility_configured',False):
            self.bindings.guest.call('catalog-eligibility',**self.eligibility_request())
            self.eligibility_configured=True
        configuration_ns=time.perf_counter_ns()-started
        changes=self.bindings.guest.call('catalog-changes')
        result=self.publish(changes['files'])
        return dict(result,configuration_ns=configuration_ns,layout_ns=changes['elapsed_ns'],
            changed_files=len(changes['files']),collection={k:v for k,v in changes.items() if k!='files'})

    def active(self, identities=False):
        started=time.perf_counter_ns()
        if identities and getattr(self,'_frozen_identities',None) is not None:
            self.last_active_metrics=dict(cached=True,total_ns=time.perf_counter_ns()-started)
            return self._frozen_identities
        guest=self.bindings.guest
        if hasattr(guest,'call_binary'):
            import catalog_query
            value=guest.call('catalog-accessed-packed')
            if isinstance(value,bytes):
                data,metrics=catalog_query.decode_reply(value)
                if len(data)%catalog_query.CHANGE.size:raise ValueError('active identity alignment')
                queried=dict(files=[dict(ino=ino,generation=generation)
                    for ino,generation,first,last in catalog_query.CHANGE.iter_unpack(data)],
                    _control=getattr(guest,'last_catalog_control',None),query=metrics)
            else:queried=guest.call('catalog-accessed')
        else:queried=guest.call('catalog-accessed')
        active=queried['files'];queried_at=time.perf_counter_ns()
        lookup=getattr(self.records,'identity',self.records.get) if identities else self.records.get
        result=[]
        if identities and hasattr(self.records,'identities'):
            result=self.records.identities(active)
        else:
            for identity in active:
                preparation=getattr(self,'preparation',None)
                row=preparation.get(identity) if preparation and not preparation.closed and not identities else lookup(identity['ino'])
                if row is not None and row['generation']==identity['generation']:
                    result.append(row if not identities or hasattr(self.records,'identity') else
                                  {k:row[k] for k in ('ino','generation','size')})
        if getattr(self,'_frozen_context',False):
            self._frozen_identities=result if identities else [{k:row[k] for k in ('ino','generation','size')} for row in result]
        self.last_active_metrics=dict(cached=False,query_ns=queried_at-started,
            lookup_ns=time.perf_counter_ns()-queried_at,queried_files=len(active),files=len(result),
            control=queried.get('_control'))
        return result

    @staticmethod
    def batches(files):
        batch=[];count=0
        for row in files:
            extents=row.get('extents')
            pieces=(dict(row,extents=extents[n:n+4096]) for n in range(0,len(extents),4096)) if extents else (row,)
            for piece in pieces:
                size=len(piece.get('extents',[]))
                if batch and (len(batch)==256 or count+size>4096):
                    yield batch;batch=[];count=0
                batch.append(piece);count+=size
        if batch:yield batch

    def handoff(self):
        guest=self.bindings.guest
        if not getattr(guest,'lightweight_features',{}).get('handoff_lazy_windows',False):
            return self._handoff()
        started=time.perf_counter_ns()
        qmp=guest.vm.qmp
        previous=qmp.execute('x-idax-window-policy',dict(eager=False))
        try:
            result=self._handoff()
        finally:
            # _handoff drains its source worker before returning or raising.
            # Restore runtime policy before the caller resumes or saves the VM.
            qmp.execute('x-idax-window-policy',dict(eager=previous['eager']))
        result['elapsed_ns']=time.perf_counter_ns()-started
        return result

    def _handoff(self):
        if self.range_query:return self.handoff_ranges()
        started=time.perf_counter_ns()
        guest=self.bindings.guest
        packed=hasattr(guest,'call_binary')
        active=self.active(identities=packed);active_done=time.perf_counter_ns()
        files=[];resident_batches=0;resident_profile=[]
        if packed:
            import catalog_query
            for start in range(0,len(active),catalog_query.MAX_FILES):
                batch=active[start:start+catalog_query.MAX_FILES]
                value=guest.call_binary('catalog-query',catalog_query.identities(batch,1))
                resident_batches+=1
                if isinstance(value,bytes):
                    decode_started=time.perf_counter_ns()
                    data,metrics=catalog_query.decode_reply(value)
                    rows=catalog_query.files(data)
                    for row in rows:
                        source=self.records.get(row['ino'])
                        if source is None or source['generation']!=row['generation'] or source['size']!=row['size']:
                            raise ValueError('resident catalog identity changed')
                        extents=catalog_query.intersect(source['extents'],row['extents'],source['size'])
                        if extents:files.append(dict(source,extents=extents))
                    metrics.update(decode_lookup_ns=time.perf_counter_ns()-decode_started,
                        _control=getattr(guest,'last_catalog_control',None))
                    resident_profile.append(metrics)
                else:
                    for old_batch in self.batches(self.records[row['ino']] for row in batch):
                        old=guest.call('catalog-resident',files=old_batch)
                        files.extend(old['files']);resident_batches+=1
                        resident_profile.append({k:v for k,v in old.items() if k!='files'})
        else:
            for batch in self.batches(row for row in active if row['extents']):
                value=guest.call('catalog-resident',files=batch)
                files.extend(value['files']);resident_batches+=1
                resident_profile.append({k:v for k,v in value.items() if k!='files'})
        resident_done=time.perf_counter_ns()
        ranges=merge_ranges([dict(index=e['binding'],generation=e['generation'],offset=e['offset'],length=e['length']) for r in files for e in r['extents']])
        ranges_done=time.perf_counter_ns()
        def prepare():
            begin=time.perf_counter_ns()
            from native_memory import prefault
            value=prefault(self.bindings.guest,ranges)
            return dict(result=value,elapsed_ns=time.perf_counter_ns()-begin)
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending=executor.submit(prepare)
            installed=dict(rows=[],elapsed_ns=0,batches=0)
            for batch in self.batches(files):
                value=self.bindings.guest.call('catalog-handoff',files=batch)
                installed['rows'].extend(value['rows']);installed['elapsed_ns']+=value['elapsed_ns'];installed['batches']+=1
                if 'kernel_profile' in value:installed.setdefault('kernel_profiles',[]).append(value['kernel_profile'])
            prepared=pending.result()
        if getattr(self,'preparation',None):self.preparation.close()
        return dict(elapsed_ns=time.perf_counter_ns()-started,active_ns=active_done-started,
            resident_ns=resident_done-active_done,ranges_ns=ranges_done-resident_done,
            active_files=len(active),active_profile=self.last_active_metrics,resident_profile=resident_profile,
            small_resident_files=sum(row['size']<524288 for row in files),
            small_resident_bytes=sum(e['length'] for row in files if row['size']<524288 for e in row['extents']),
            resident_batches=resident_batches,files=len(files),installed=installed,prepared=prepared,bytes=sum(e['length'] for r in files for e in r['extents']))

    def hot(self):
        if self.range_query:
            files,profiles,epoch=self.current_ranges(2)
            self.last_hot_metrics=dict(total_ns=sum(p['elapsed_ns'] for p in profiles),
                active=dict(cached=False,files=sum(p['visited'] for p in profiles)),batches=profiles,
                epoch=epoch,handle_opens=0)
            return [e for row in files for e in row['extents']]
        started=time.perf_counter_ns();rows=[];profiles=[]
        guest=self.bindings.guest;active=self.active(identities=True)
        if hasattr(guest,'call_binary'):
            import catalog_query
            for start in range(0,len(active),catalog_query.MAX_FILES):
                batch=active[start:start+catalog_query.MAX_FILES]
                value=guest.call_binary('catalog-query',catalog_query.identities(batch,2))
                if isinstance(value,bytes):
                    decoded=time.perf_counter_ns();data,metrics=catalog_query.decode_reply(value)
                    rows.extend(catalog_query.extents(data))
                    metrics.update(decode_ns=time.perf_counter_ns()-decoded,
                        _control=getattr(guest,'last_catalog_control',None));profiles.append(metrics)
                else:
                    for old_batch in self.batches(batch):
                        old=guest.call('catalog-hot',files=old_batch)
                        rows.extend(old['rows']);profiles.append({k:v for k,v in old.items() if k!='rows'})
        else:
            for batch in self.batches(active):
                value=guest.call('catalog-hot',files=batch)
                rows.extend(value['rows']);profiles.append({k:v for k,v in value.items() if k!='rows'})
        self.last_hot_metrics=dict(total_ns=time.perf_counter_ns()-started,active=self.last_active_metrics,batches=profiles)
        return rows

    def current_ranges(self,mode):
        import catalog_query
        ino=page=epoch=0;files=[];profiles=[]
        while ino!=(1<<64)-1:
            value=self.bindings.guest.call('catalog-ranges',mode=mode,ino=ino,page=page,epoch=epoch)
            data,metrics=catalog_query.decode_reply(value)
            rows=catalog_query.range_files(data)
            next_ino,next_page=metrics['ino'],metrics['page']
            if (next_ino,next_page)<=(ino,page):raise ValueError('catalog range cursor did not advance')
            if epoch and metrics['epoch']!=epoch:raise ValueError('catalog range epoch changed')
            if rows and files and rows[0]['ino']==files[-1]['ino']:
                first=rows.pop(0)
                if any(first[k]!=files[-1][k] for k in ('generation','size')):
                    raise ValueError('catalog range identity changed between batches')
                previous=files[-1]['extents'][-1]
                if first['extents'][0]['logical']<previous['logical']+previous['length']:
                    raise ValueError('catalog ranges overlap between batches')
                files[-1]['extents'].extend(first['extents'])
            files.extend(rows);profiles.append(metrics)
            ino,page,epoch=next_ino,next_page,metrics['epoch']
        return files,profiles,epoch

    def handoff_ranges(self):
        started=time.perf_counter_ns()
        files,profiles,epoch=self.current_ranges(1)
        collected=time.perf_counter_ns()
        ranges=merge_ranges([dict(index=e['binding'],generation=e['generation'],offset=e['offset'],length=e['length'])
            for row in files for e in row['extents']])
        ranges_done=time.perf_counter_ns()
        guest=self.bindings.guest
        source_only=(getattr(guest,'prefault_fd',False) and
            getattr(guest,'lightweight_features',{}).get('handoff_source_only',False))
        def prepare():
            begin=time.perf_counter_ns()
            from native_memory import prefault
            value=prefault(guest,ranges,source_only=source_only)
            return dict(result=value,source_only=source_only,elapsed_ns=time.perf_counter_ns()-begin)
        installed=dict(rows=[],elapsed_ns=0,batches=0,handle_opens=0,profiles=[])
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending=executor.submit(prepare)
            for batch in self.batches(files):
                tick=time.perf_counter_ns()
                value=self.bindings.guest.call('catalog-range-handoff',files=batch,epoch=epoch)
                installed['profiles'].append(dict(host_ns=time.perf_counter_ns()-tick,
                    **{k:v for k,v in value.items() if k!='rows'}))
                installed['rows'].extend(value['rows'])
                installed['elapsed_ns']+=value['elapsed_ns'];installed['batches']+=1
            prepared=pending.result()
        if getattr(self,'preparation',None):self.preparation.close()
        active=dict(cached=False,total_ns=collected-started,files=len(files))
        return dict(elapsed_ns=time.perf_counter_ns()-started,active_ns=0,
            resident_ns=collected-started,ranges_ns=ranges_done-collected,
            active_files=sum(p['visited'] for p in profiles),active_profile=active,resident_profile=profiles,
            small_resident_files=sum(row['size']<524288 for row in files),
            small_resident_bytes=sum(e['length'] for row in files if row['size']<524288 for e in row['extents']),
            resident_batches=len(profiles),files=len(files),installed=installed,prepared=prepared,
            bytes=sum(e['length'] for row in files for e in row['extents']),handle_opens=0,epoch=epoch)
