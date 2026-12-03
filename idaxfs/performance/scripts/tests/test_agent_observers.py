import json
from pathlib import Path
import sys
import tempfile
import unittest
import struct
import gzip
from unittest.mock import patch, mock_open

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'benchmarks/support'), str(ROOT/'performance/scripts')]
from agent_io import summarize
from agent_cache_observer import host_pages
from agent_io_reconcile import reconcile


class FileIOAccounting(unittest.TestCase):
    def test_regular_files_process_tree_and_resumed_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'data'
            path.write_text('hello')
            trace = f'''100 12.000001 read(3<{path}>, ""..., 5) = 5 <0.000010>
100 12.000002 write(1<pipe:[55]>, ""..., 10) = 10 <0.000002>
101 12.000003 pwrite64(4<{path}>, ""..., 3, 0 <unfinished ...>
101 12.000004 <... pwrite64 resumed>) = 3 <0.000040>
101 12.000005 fsync(4<{path}>) = 0 <0.001000>
101 12.000006 read(5</proc/self/status>, ""..., 12) = 12 <0.000010>
101 12.000007 read(6<{directory}>, 0x123, 12) = -1 EISDIR (Is a directory) <0.000001>
'''
            result = summarize(trace, directory)
            self.assertEqual(result['logical_read_bytes'], 5)
            self.assertEqual(result['logical_write_bytes'], 3)
            self.assertEqual(result['read_calls'], 1)
            self.assertEqual(result['write_calls'], 1)
            self.assertEqual(result['write_ns'], 40000)
            self.assertEqual(result['fsync_ns'], 1000000)
            self.assertEqual(result['fsync_calls'], 1)
            self.assertEqual(result['failed_calls'], 1)
            self.assertEqual(result['excluded_calls'], 2)
            self.assertEqual(result['unfinished_calls'], 0)

    def test_sync_on_directory_is_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            value = summarize(f'100 12.0 fsync(3<{directory}>) = 0 <0.01>', directory)
            self.assertEqual(value['fsync_calls'], 0)
            self.assertEqual(value['excluded_calls'], 1)

    def test_external_deleted_marker_and_negative_file_descriptor(self):
        trace = '''100 12.0 write(3</tmp/#123>(deleted), ""..., 9) = 9 <0.000010>
100 12.1 read(3</tmp/#123>(deleted), "", 9) = 0 <0.000020>
100 12.2 fsync(3</tmp/#123>(deleted)) = 0 <0.002>
100 12.3 read(-1, 0x123, 9) = -1 EBADF (Bad file descriptor) <0.000001>'''
        result = summarize(trace, '/mnt/task')
        self.assertEqual(result['logical_write_bytes'],9)
        self.assertEqual(result['read_calls'],1)
        self.assertEqual(result['fsync_calls'],1)
        self.assertEqual(result['fsync_ns'],2000000)
        self.assertEqual(result['failed_calls'],1)
        self.assertEqual(result['unclassified_calls'],0)
        self.assertEqual(result['trace_format_version'],2)

    def test_transient_files_and_chroot_pseudo_files(self):
        trace = '''100 12.0 write(3</mnt/task/tmp/replaced>, ""..., 9) = 9 <0.00001>
100 12.1 write(4</mnt/task/dev/null<char 1:3>>, ""..., 9) = 9 <0.00001>
100 12.2 read(5</mnt/task/proc/100/maps>, ""..., 9) = 9 <0.00001>
100 12.3 write(6</mnt/task/dev/shm/temp-file>, ""..., 7) = 7 <0.00001>
100 12.4 fsync(3</mnt/task/tmp/replaced>) = 0 <0.002>'''
        value = summarize(trace, '/mnt/task')
        self.assertEqual(value['logical_write_bytes'], 16)
        self.assertEqual(value['logical_read_bytes'], 0)
        self.assertEqual(value['transient_file_calls'], 2)
        self.assertEqual(value['excluded_calls'], 2)
        self.assertEqual(value['fsync_calls'], 1)
        self.assertEqual(value['fsync_ns'], 2000000)
        self.assertEqual(value['unclassified_calls'], 0)


class PhysicalCacheAccounting(unittest.TestCase):
    def test_regular_pages_only_and_cross_vm_deduplication(self):
        guest = dict(file_lru_ranges=[[0, 3]], file_lru_pages=3,
                     regular_file_ranges=[[1, 2]], regular_file_pages=2,
                     start_ns=0, end_ns=10)
        rows = [dict(pid=pid, slot=pid, role=str(pid), guest=guest,
                     mappings=[dict(gpa=0, length=4096*3, hva=4096*10)]) for pid in [1,2]]
        with patch('builtins.open', mock_open()), patch('agent_cache_observer.os.pread') as pread:
            pread.side_effect = [struct.pack('QQ', (1 << 63)|7, (1 << 63)|8),
                                 struct.pack('QQ', (1 << 63)|7, 0)]
            pages, summaries = host_pages(rows)
        self.assertEqual(pages, {7,8})
        self.assertEqual(summaries[1]['absent_host_ptes'], 1)
        self.assertEqual(pread.call_args_list[0].args[1:], (16, 11*8))


class TraceReconciliation(unittest.TestCase):
    def test_deleted_annotation_and_resumed_call_are_recovered(self):
        trace = '''100 12.0 write(3</tmp/#123>(deleted), ""..., 9 <unfinished ...>
100 12.1 <... write resumed>) = 9 <0.000040>
100 12.2 read(3</tmp/#123>(deleted), "", 9) = 0 <0.000010>
100 12.3 write(1<pipe:[42]>, ""..., 4) = 4 <0.000001>'''
        stored = summarize('100 12.3 write(1<pipe:[42]>, ""..., 4) = 4 <0.000001>', '/')
        stored['trace_format_version'] = 1
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'trace.gz'
            with gzip.open(path,'wt') as stream:
                stream.write(trace)
            result = reconcile(path,stored)
        self.assertEqual(result['trace_calls'],3)
        self.assertEqual(result['recovered_deleted_calls'],2)
        self.assertEqual(result['logical_write_bytes'],9)
        self.assertEqual(result['read_calls'],1)
        self.assertEqual(result['write_ns'],40000)
        self.assertEqual(stored['logical_write_bytes'],0)

    def test_version_two_is_not_counted_twice_and_unparsed_calls_fail(self):
        stored = summarize('', '/')
        stored.update(trace_format_version=2,read_calls=1,logical_read_bytes=5,read_ns=10000)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'trace.gz'
            with gzip.open(path,'wt') as stream:
                stream.write('100 12.0 read(3</tmp/#123>(deleted), ""..., 5) = 5 <0.000010>')
            result = reconcile(path,stored)
            self.assertEqual(result['logical_read_bytes'],5)
            self.assertEqual(result['recovered_deleted_calls'],0)
            with gzip.open(path,'wt') as stream:
                stream.write('100 12.0 read(UNSUPPORTED) = 5 <0.000010>')
            with self.assertRaises(ValueError):
                reconcile(path,stored)


if __name__ == '__main__':
    unittest.main()
