import io
from pathlib import Path
import socket
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'benchmarks'))
from control_channel import Channel


class ControlTests(unittest.TestCase):
    def test_fragmented_large_messages_and_early_receipts(self):
        a, b = socket.socketpair()
        a.settimeout(5)
        b.settimeout(5)
        host = Channel(a.makefile('rwb'), connection=a)
        guest = Channel(b.makefile('rwb'), connection=b)
        payload = list(range(20000))
        errors = []
        def send():
            try:
                host.send('receipts-2.json', payload)
                host.send('install-2.json', {'generation': 2})
                self.assertEqual(host.receive('ack'), 2)
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=send)
        thread.start()
        try:
            self.assertEqual(guest.receive('install-2.json'), {'generation': 2})
            self.assertEqual(guest.receive('receipts-2.json'), payload)
            guest.send('ack', 2)
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
        finally:
            host.close()
            guest.close()

    def test_eof_and_duplicate_messages_fail(self):
        for data in [b'', b'{"name":"x","value":1}\n' * 2]:
            with self.assertRaises(RuntimeError):
                Channel(io.BytesIO(data)).receive('different')
