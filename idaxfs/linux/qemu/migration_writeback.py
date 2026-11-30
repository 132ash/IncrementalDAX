"""Bounded asynchronous writeback of completed RAM-file chunks before fsync."""
import ctypes
import os
import threading
import time


class Writeback:
    def __init__(self,fd,chunk=64<<20,interval=.005,sync=None):
        if chunk<=0 or chunk%4096 or interval<=0:raise ValueError('writeback bounds')
        self.fd=fd;self.chunk=chunk;self.interval=interval
        self.done=threading.Event();self.error=None
        self.offset=self.queries=self.calls=self.cpu_ns=self.submit_ns=0
        if sync is None:
            libc=ctypes.CDLL(None,use_errno=True)
            operation=libc.sync_file_range
            operation.argtypes=[ctypes.c_int,ctypes.c_longlong,ctypes.c_longlong,ctypes.c_uint]
            operation.restype=ctypes.c_int
            def sync(fd,offset,length):
                if operation(fd,offset,length,2):raise OSError(ctypes.get_errno(),'RAM writeback')
        self.sync=sync
        self.thread=threading.Thread(target=self.run,name='ram-writeback')
        self.thread.start()

    def advance(self):
        size=os.fstat(self.fd).st_size;self.queries+=1
        if size-self.offset<self.chunk:return
        started=time.perf_counter_ns()
        self.sync(self.fd,self.offset,self.chunk)
        self.submit_ns+=time.perf_counter_ns()-started
        self.offset+=self.chunk;self.calls+=1

    def run(self):
        started=time.thread_time_ns()
        try:
            while not self.done.is_set():
                self.advance();self.done.wait(self.interval)
        except BaseException as error:self.error=error
        finally:self.cpu_ns=time.thread_time_ns()-started

    def close(self):
        started=time.perf_counter_ns();self.done.set();self.thread.join()
        if self.error:raise self.error
        return dict(chunk_bytes=self.chunk,interval_ms=self.interval*1000,submitted_bytes=self.offset,
            calls=self.calls,queries=self.queries,cpu_ns=self.cpu_ns,submit_ns=self.submit_ns,
            join_ns=time.perf_counter_ns()-started,thread_alive=self.thread.is_alive())
