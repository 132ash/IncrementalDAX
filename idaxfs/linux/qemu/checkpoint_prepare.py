"""Optional bounded preparation of published immutable catalog records."""
from collections import OrderedDict,deque
import os
import sys
import threading
import time

MODES=('off','record','sync','idle','runtime','combined')


class Preparation:
    LIMIT_BYTES=4<<20
    LIMIT_ITEMS=1024
    CPU_NS=10_000_000
    SLICE_NS=500_000
    RESERVE_BYTES=512<<10

    def __init__(self,records,mode):
        if mode not in MODES or mode=='off':raise ValueError(mode)
        self.records,self.mode=records,mode
        self.queue=deque();self.queued=set();self.cache=OrderedDict()
        self.bytes=0;self.stop=threading.Event();self.thread=None;self.error=None
        self.window=time.monotonic_ns();self.window_cpu=0
        self.counters=dict(offered=0,duplicates=0,overflow=0,prepared=0,hits=0,misses=0,
            invalidated=0,evicted=0,large_records=0,abandoned=0,cpu_ns=0,foreground_cpu_ns=0,
            queue_peak=0,retained_peak_bytes=self.RESERVE_BYTES,max_slice_ns=0,max_slice_cpu_ns=0,
            max_window_cpu_ns=0,cancel_ns=0,max_cancel_ns=0,record_wall_ns=0,segment_overflow=0)
        self.segments=[];self.closed=False

    def offer(self,identities):
        started=time.thread_time_ns()
        for item in identities:
            key=(item['ino'],item['generation'])
            self.counters['offered']+=1
            if key in self.queued or key in self.cache:
                self.counters['duplicates']+=1;continue
            if len(self.queue)==self.LIMIT_ITEMS:
                self.counters['overflow']+=1;continue
            self.queue.append(key);self.queued.add(key)
        self.counters['queue_peak']=max(self.counters['queue_peak'],len(self.queue))
        self.counters['foreground_cpu_ns']+=time.thread_time_ns()-started

    def record(self,guest):
        self.pause();started=time.perf_counter_ns();cpu=time.thread_time_ns()
        rows=guest.call('catalog-accessed')['files']
        self.counters['foreground_cpu_ns']+=time.thread_time_ns()-cpu
        self.offer(rows)
        self.counters['record_wall_ns']+=time.perf_counter_ns()-started

    def invalidate(self,files):
        self.pause()
        changed={r['ino'] for r in files}
        for key in list(self.cache):
            if key[0] in changed:
                _,size=self.cache.pop(key);self.bytes-=size;self.counters['invalidated']+=1
        keep=deque(key for key in self.queue if key[0] not in changed)
        self.counters['abandoned']+=len(self.queue)-len(keep)
        self.queue=keep;self.queued=set(keep)

    @staticmethod
    def size(row):
        # Include owned containers and all referenced scalars. Shared keys are
        # counted too, making this an upper bound on retained Python objects.
        size=sys.getsizeof(row)+sum(sys.getsizeof(k)+sys.getsizeof(v) for k,v in row.items())
        for extent in row['extents']:
            size+=sys.getsizeof(extent)+sum(sys.getsizeof(k)+sys.getsizeof(v) for k,v in extent.items())
        return size+192

    def slice(self):
        now=time.monotonic_ns()
        if now-self.window>=1_000_000_000:self.window=now;self.window_cpu=0
        if self.window_cpu>=self.CPU_NS-2*self.SLICE_NS or not self.queue:return False
        start=time.perf_counter_ns();cpu=time.thread_time_ns()
        while self.queue and not self.stop.is_set():
            key=self.queue.popleft();self.queued.remove(key)
            identity=self.records.identity(key[0],with_count=True)
            if identity is None or identity['generation']!=key[1]:
                self.counters['abandoned']+=1
            elif identity['extent_count']>64:
                self.counters['large_records']+=1
            else:
                row=self.records.get(key[0]);size=self.size(row)
                while self.cache and (self.bytes+size+self.RESERVE_BYTES>self.LIMIT_BYTES or len(self.cache)==self.LIMIT_ITEMS):
                    _,(_,old)=self.cache.popitem(last=False);self.bytes-=old;self.counters['evicted']+=1
                if self.bytes+size+self.RESERVE_BYTES<=self.LIMIT_BYTES:
                    self.cache[key]=(row,size);self.bytes+=size;self.counters['prepared']+=1
            if time.thread_time_ns()-cpu>=self.SLICE_NS or time.perf_counter_ns()-start>=self.SLICE_NS:break
        end=time.perf_counter_ns();used=time.thread_time_ns()-cpu
        self.window_cpu+=used;self.counters['cpu_ns']+=used
        self.counters['max_slice_ns']=max(self.counters['max_slice_ns'],end-start)
        self.counters['max_slice_cpu_ns']=max(self.counters['max_slice_cpu_ns'],used)
        self.counters['max_window_cpu_ns']=max(self.counters['max_window_cpu_ns'],self.window_cpu)
        self.counters['retained_peak_bytes']=max(self.counters['retained_peak_bytes'],self.bytes+self.RESERVE_BYTES)
        if len(self.segments)<512:self.segments.append(dict(start_ns=start,end_ns=end,cpu_ns=used,background=threading.current_thread() is self.thread))
        else:self.counters['segment_overflow']+=1
        return True

    def run_sync(self):
        self.pause();self.stop.clear()
        while self.slice():pass

    def start(self):
        if self.mode=='record' or self.thread or not self.queue:return
        self.stop.clear()
        def worker():
            try:
                os.setpriority(os.PRIO_PROCESS,threading.get_native_id(),10)
                while not self.stop.is_set() and self.queue:
                    if not self.slice():self.stop.wait(max(.001,(self.window+1_000_000_000-time.monotonic_ns())/1e9))
                    else:self.stop.wait(.001)
            except BaseException as error:self.error=error
        self.thread=threading.Thread(target=worker,name='idax-prepare',daemon=True);self.thread.start()

    def pause(self):
        started=time.perf_counter_ns();self.stop.set()
        if self.thread:self.thread.join();self.thread=None
        elapsed=time.perf_counter_ns()-started
        self.counters['cancel_ns']+=elapsed;self.counters['max_cancel_ns']=max(self.counters['max_cancel_ns'],elapsed)
        if self.error:raise self.error

    def get(self,identity):
        key=(identity['ino'],identity['generation'])
        value=self.cache.get(key)
        if value is None:self.counters['misses']+=1;return self.records.get(key[0])
        self.counters['hits']+=1
        return value[0]

    def close(self):
        try:self.pause()
        finally:
            self.queue.clear();self.queued.clear();self.cache.clear();self.bytes=0;self.closed=True

    def report(self):
        return dict(self.counters,mode=self.mode,queue_items=len(self.queue),cached_items=len(self.cache),
            retained_bytes=self.bytes+(0 if self.closed else self.RESERVE_BYTES),worker_alive=bool(self.thread and self.thread.is_alive()),
            segments=self.segments,limits=dict(bytes=self.LIMIT_BYTES,items=self.LIMIT_ITEMS,cpu_ns_per_second=self.CPU_NS,slice_target_ns=1_000_000))
