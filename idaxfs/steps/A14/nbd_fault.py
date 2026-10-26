"""Test-only NBD relay: hold one completed write response until explicitly released.

The real OverlayBD service still performs all I/O. Holding its response keeps
one guest BIO in flight while the application writes the same private folio.
"""
from pathlib import Path
import socket
import struct
import tempfile
import threading
from prototype import receive


class HeldWrite:
    def __init__(self, upstream):
        self.upstream = upstream
        self.directory = tempfile.TemporaryDirectory(prefix='a14-hold-')
        self.path = Path(self.directory.name) / 'nbd'
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.path))
        self.listener.listen(1)
        self.logical = None
        self.held = threading.Event()
        self.release = threading.Event()
        self.error = None
        self.client = self.backend = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @property
    def drive(self):
        return f'nbd:unix:{self.path}'

    def _run(self):
        try:
            self.client, _ = self.listener.accept()
            self.backend = socket.socket(socket.AF_UNIX)
            self.backend.connect(str(self.upstream))
            self.client.sendall(receive(self.backend, 152))
            while True:
                header = receive(self.client, 28)
                _, _, command, _, offset, length = struct.unpack('!IHHQQI', header)
                data = receive(self.client, length) if command == 1 else b''
                self.backend.sendall(header + data)
                if command == 2:
                    return
                response = receive(self.backend, 16)
                if command == 0 and struct.unpack('!I', response[4:8])[0] == 0:
                    response += receive(self.backend, length)
                if command == 1 and self.logical is not None and offset <= self.logical < offset + length:
                    self.logical = None
                    self.held.set()
                    if not self.release.wait(30):
                        raise TimeoutError('held write was not released')
                self.client.sendall(response)
        except (EOFError, OSError):
            pass  # VM disconnect/cleanup
        except Exception as error:
            self.error = error
        finally:
            for connection in (self.client, self.backend):
                if connection:
                    connection.close()

    def close(self):
        self.release.set()
        for connection in (self.client, self.backend):
            if connection:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.listener.close()
        self.thread.join(timeout=5)
        self.directory.cleanup()
