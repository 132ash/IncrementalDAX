import io
from pathlib import Path
import socket
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'benchmarks/support'))
from control_channel import Channel


class ControlTests(unittest.TestCase):
    def test_binary_and_json_share_ordered_stream(self):
        stream = io.BytesIO()
        channel = Channel(stream)
        payload = bytes(range(256)) * 4096
        channel.send('handoff', payload)
        channel.send('next', {'generation': 3})
        self.assertEqual(channel.metrics['send_bytes'],len(stream.getvalue()))
        stream.seek(0)
        self.assertEqual(channel.receive('next'), {'generation': 3})
        self.assertEqual(channel.receive('handoff'), payload)
        self.assertEqual(channel.metrics['receive_bytes'],channel.metrics['send_bytes'])
        for data in (b'{"name":"bad","binary_bytes":-1}\n',
                     b'{"name":"bad","binary_bytes":67108865}\n',
                     b'{"name":"bad","binary_bytes":8}\nshort'):
            with self.assertRaises(RuntimeError):
                Channel(io.BytesIO(data)).receive('bad')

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

    def test_per_operation_binary_limit_precedes_body_allocation(self):
        channel=Channel(io.BytesIO(b'{"name":"catalog","binary_bytes":4096}\n'))
        with self.assertRaisesRegex(RuntimeError,'invalid checkpoint binary size'):
            channel.receive('catalog',max_binary_bytes=1024)

    def test_eof_and_duplicate_messages_fail(self):
        for data in [b'', b'{"name":"x","value":1}\n' * 2]:
            with self.assertRaises(RuntimeError):
                Channel(io.BytesIO(data)).receive('different')
