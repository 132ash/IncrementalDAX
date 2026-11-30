"""A RAM writer submits whole existing chunks and closes before its FD owner."""
import os
from pathlib import Path
import sys
import threading
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'linux/qemu'))
from migration_writeback import Writeback


class WritebackTests(unittest.TestCase):
    def test_range_bound_and_worker_shutdown(self):
        fd=os.memfd_create('ram-writeback-test');submitted=threading.Event();calls=[]
        def sync(fd,offset,length):
            calls.append((offset,length))
            if len(calls)==3:submitted.set()
        try:
            os.write(fd,b'R'*(3*4096+17))
            worker=Writeback(fd,chunk=4096,interval=.0001,sync=sync)
            self.assertTrue(submitted.wait(2));value=worker.close()
            self.assertEqual(calls,[(0,4096),(4096,4096),(8192,4096)])
            self.assertEqual(value['submitted_bytes'],12288);self.assertFalse(value['thread_alive'])
            self.assertEqual(os.pread(fd,3*4096+17,0),b'R'*(3*4096+17))
        finally:os.close(fd)

    def test_writeback_error_reaches_file_owner_and_thread_stops(self):
        fd=os.memfd_create('ram-writeback-failure');failed=threading.Event()
        def sync(*args):failed.set();raise OSError(5,'injected writeback failure')
        try:
            os.ftruncate(fd,4096);worker=Writeback(fd,chunk=4096,sync=sync)
            self.assertTrue(failed.wait(2))
            with self.assertRaises(OSError):worker.close()
            self.assertFalse(worker.thread.is_alive())
            self.assertEqual(os.fstat(fd).st_size,4096)
        finally:os.close(fd)


if __name__=='__main__':unittest.main()
