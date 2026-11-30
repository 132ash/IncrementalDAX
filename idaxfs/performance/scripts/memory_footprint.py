"""Source-coordinate accounting and lightweight phase marks for memory trials."""
from bisect import bisect_right
import ctypes as C
import json
import mmap
import os
from pathlib import Path
import time

PAGE=4096


def merge_intervals(rows):
    merged=[]
    for begin,end in sorted(rows):
        if begin>=end:continue
        if merged and begin<=merged[-1][1]:merged[-1][1]=max(end,merged[-1][1])
        else:merged.append([begin,end])
    return merged


def resident_ranges(path):
    size=path.stat().st_size
    if not size:return []
    with path.open('rb') as stream,mmap.mmap(stream.fileno(),size,access=mmap.ACCESS_COPY) as view:
        buf=(C.c_char*size).from_buffer(view)
        try:
            vec=(C.c_ubyte*((size+PAGE-1)//PAGE))()
            if C.CDLL(None).mincore(C.c_void_p(C.addressof(buf)),C.c_size_t(size),vec):raise OSError('mincore')
            rows=[]
            for n,value in enumerate(vec):
                if not value&1:continue
                if rows and rows[-1][1]==n*PAGE:rows[-1][1]+=PAGE
                else:rows.append([n*PAGE,(n+1)*PAGE])
            return rows
        finally:del buf


def source_manifest(backend,image_bytes):
    from native import sources
    rows=[]
    for offset in range(0,image_bytes,256<<20):
        value,fds=sources(backend,offset,min(256<<20,image_bytes-offset))
        try:
            for r in value['runs']:
                if r['kind']!='immutable':continue
                source=value['sources'][r['source']]
                rows.append(dict(logical=r['logical'],length=r['length'],offset=r['file_offset'],
                    device=source['device'],inode=source['inode'],generation=0))
        finally:
            for fd in fds:os.close(fd)
    return sorted(rows,key=lambda r:r['logical'])


def cache_coordinates(observed,layouts,runs):
    files={r['ino']:r for r in layouts};starts=[r['logical'] for r in runs];coordinates=[]
    for row in observed['files']:
        file=files[row['ino']]
        for cached in row['ranges']:
            for extent in file['extents']:
                begin=max(cached['logical'],extent['logical'])
                end=min(cached['logical']+cached['length'],extent['logical']+extent['length'])
                if begin>=end:continue
                physical=extent['physical']+begin-extent['logical'];limit=physical+end-begin
                index=max(0,bisect_right(starts,physical)-1)
                while index<len(runs) and runs[index]['logical']<limit:
                    source=runs[index];b=max(physical,source['logical']);e=min(limit,source['logical']+source['length'])
                    b=(b+PAGE-1)//PAGE*PAGE;e=e//PAGE*PAGE
                    if b<e:coordinates.append(dict(device=source['device'],inode=source['inode'],generation=source['generation'],
                        offset=source['offset']+b-source['logical'],length=e-b))
                    index+=1
    groups={}
    for r in coordinates:groups.setdefault((r['device'],r['inode'],r['generation']),[]).append((r['offset'],r['offset']+r['length']))
    return [dict(device=key[0],inode=key[1],generation=key[2],offset=b,length=e-b)
            for key,intervals in sorted(groups.items()) for b,e in merge_intervals(intervals)]


def cache_observation(sessions,layouts,runs):
    started=time.perf_counter_ns();rows=[]
    for s in sessions:
        value=s.call('catalog-cache-resident',files=layouts)
        coords=cache_coordinates(value,layouts,runs)
        rows.append(dict(instance=s.work.name,coordinates=coords,bytes=sum(r['length'] for r in coords),
            excluded_changed_or_tail_bytes=value['excluded_changed_or_tail_bytes'],observation_ns=value['elapsed_ns'],files=value['files']))
    groups={}
    for row in rows:
        for r in row['coordinates']:groups.setdefault((r['device'],r['inode'],r['generation']),[]).append((r['offset'],r['offset']+r['length']))
    union=sum(e-b for intervals in groups.values() for b,e in merge_intervals(intervals))
    total=sum(r['bytes'] for r in rows)
    return dict(instances=rows,sum_bytes=total,union_bytes=union,duplicate_bytes=total-union,
        elapsed_ns=time.perf_counter_ns()-started,body_read_bytes=0,identity='sealed device/inode, base generation 0, source byte offset')


def phase(result,name,monitor=None):
    row=dict(name=name,ns=time.perf_counter_ns())
    if monitor:
        sample=monitor.capture()
        row.update(cgroup_current_bytes=sample['current'],cgroup_peak_bytes=int((monitor.path/'memory.peak').read_text()),
                   cpu=sample['cpu'],cpu_psi=sample['cpu_psi'],io_psi=sample['io_psi'],host_cpu=sample['host_cpu'])
    result.setdefault('phases',[]).append(row)


def source_access_trace(trace):
    """Union trace events before inode eviction can retire their entry bitmaps."""
    import re
    groups={};events=0
    for kind,binding,generation,offset,length in re.findall(
            r'idax_native_access: kind=(\d+) binding=(\d+) generation=(\d+) offset=(\d+) length=(\d+)',trace):
        kind,binding,generation,offset,length=map(int,(kind,binding,generation,offset,length))
        groups.setdefault((kind,binding,generation),[]).append((offset,offset+length));events+=1
    rows=[dict(kind=k[0],binding=k[1],generation=k[2],offset=b,length=e-b)
          for k,ranges in sorted(groups.items()) for b,e in merge_intervals(ranges)]
    return dict(events=events,ranges=rows,bytes_by_kind={str(kind):sum(r['length'] for r in rows if r['kind']==kind) for kind in (1,2,3)})


def trim_controller():
    """Release completed control-plane temporaries at the inference boundary."""
    import gc
    def rss():
        return {line.split(':')[0]:int(line.split()[1])*1024
                for line in Path('/proc/self/smaps_rollup').read_text().splitlines()
                if line.startswith(('Rss:','Anonymous:','Private_Dirty:'))}
    started=time.perf_counter_ns();cpu=time.thread_time_ns();before=rss()
    collected=gc.collect();trimmed=C.CDLL(None).malloc_trim(0);after=rss()
    return dict(before_bytes=before,after_bytes=after,released_rss_bytes=before['Rss']-after['Rss'],
        collected_objects=collected,allocator_trimmed=bool(trimmed),cpu_ns=time.thread_time_ns()-cpu,
        elapsed_ns=time.perf_counter_ns()-started)
