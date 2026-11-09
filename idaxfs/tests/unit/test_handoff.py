"""Check the wire ABI and reject malformed frames before submitting ioctls."""
import ctypes as C
import errno
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'linux/qemu'))
from handoff import encode


class HandoffTests(unittest.TestCase):
    def test_binary_layout_and_native_validation(self):
        delta = dict(generation=7, length=8192, sealed_layer=3, extents=[
            dict(logical=0, offset=4096, length=8192, binding=1, generation=2)])
        receipts = [dict(logical=0, offset=4096), dict(logical=4096, offset=None)]
        data = encode(delta, receipts)
        self.assertEqual(len(data), 48 + 2 * 16 + 40)
        self.assertEqual(struct.unpack_from('<QQ', data, 64), (4096, 2**64 - 1))
        with tempfile.TemporaryDirectory() as directory:
            library = Path(directory) / 'handoff.so'
            subprocess.run(['cc', '-shared', '-fPIC', '-O2', '-Wall', '-Wextra', '-Werror',
                '-I', str(ROOT / 'linux/idax'), str(ROOT / 'benchmarks/workloads/handoff.c'),
                '-o', str(library)], check=True)
            helper = C.CDLL(str(library)).idax_handoff
            helper.argtypes = [C.c_int, C.c_uint32, C.c_int, C.c_uint64,
                               C.c_char_p, C.c_size_t, C.POINTER(C.c_double)]
            def call(payload, generation=7):
                return helper(-1, 0, -1, generation, payload, len(payload), (C.c_double * 2)())
            self.assertEqual(call(data), -errno.EBADF)
            self.assertEqual(call(data, generation=8), -errno.EINVAL)
            for payload in (data[:47], data[:-1], data + b'0', b'0' + data[1:]):
                self.assertEqual(call(payload), -errno.EINVAL)
            for offset, value in ((32, 2**64-1), (48, 1), (64, 0), (80+16, 0),
                                  (80+24, 1024), (80+8, 2**64-4096)):
                changed = bytearray(data)
                struct.pack_into('<Q', changed, offset, value)
                self.assertEqual(call(bytes(changed)), -errno.EINVAL)
