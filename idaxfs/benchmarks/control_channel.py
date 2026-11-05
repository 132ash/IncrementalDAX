"""Ordered JSON messages over a persistent virtio serial connection.

The files beside the socket are audit artifacts. They are never polled for
checkpoint progress. Both peers block in read until the next event arrives.
"""
import io
import json
import socket
from pathlib import Path
import time


class Channel:
    def __init__(self, stream, log=None, connection=None):
        self.stream, self.log, self.connection = stream, log, connection
        self.pending = {}
        self.on_event = None
        self.wait_ns = 0

    def _write(self, data):
        data = memoryview(data)
        while data:
            written = self.stream.write(data)
            if not written:
                raise RuntimeError('checkpoint control write made no progress')
            data = data[written:]

    def send(self, name, value):
        message = dict(name=name, value=value)
        if isinstance(value, bytes):
            message = dict(name=name, binary_bytes=len(value))
        self._write((json.dumps(message, separators=(',', ':')) + '\n').encode())
        if isinstance(value, bytes):
            self._write(value)
        self.stream.flush()
        self._record('send', message)

    def receive(self, name):
        start = time.perf_counter_ns()
        try:
            while name not in self.pending:
                line = self.stream.readline(64 << 20)
                if not line or not line.endswith(b'\n'):
                    raise RuntimeError('checkpoint control channel closed or oversized message')
                message = json.loads(line)
                key = message['name']
                value = message.get('value')
                if 'binary_bytes' in message:
                    size = message['binary_bytes']
                    if type(size) is not int or not 0 <= size <= 64 << 20:
                        raise RuntimeError('invalid checkpoint binary size')
                    chunks, remaining = [], size
                    while remaining:
                        chunk = self.stream.read(remaining)
                        if not chunk:
                            raise RuntimeError('truncated checkpoint binary message')
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    value = b''.join(chunks)
                if self.on_event and self.on_event(key, value):
                    self._record('receive', message)
                    continue
                if key in self.pending or len(self.pending) >= 8:
                    raise RuntimeError('duplicate or out-of-order checkpoint message')
                self.pending[key] = value
                self._record('receive', message)
            return self.pending.pop(name)
        finally:
            self.wait_ns += time.perf_counter_ns() - start

    def _record(self, direction, message):
        if self.log:
            self.log.write(json.dumps(dict(direction=direction, monotonic_ns=time.monotonic_ns(),
                                          **message)) + '\n')
            self.log.flush()

    def close(self):
        self.stream.close()
        if self.connection:
            self.connection.close()
        if self.log:
            self.log.close()


def host_channel(work):
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(1800)
    connection.connect(str(work / 'control.sock'))
    return Channel(connection.makefile('rwb'), (work / 'control.jsonl').open('w'), connection)


def guest_channel():
    for entry in Path('/sys/class/virtio-ports').glob('*'):
        if (entry / 'name').read_text().strip() == 'idax-bench':
            stream = open('/dev/' + entry.name, 'r+b', buffering=0)
            return Channel(io.BufferedRWPair(stream, stream, 65536))
    raise RuntimeError('missing idax-bench virtio serial port')
