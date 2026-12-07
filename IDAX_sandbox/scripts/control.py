"""Internal FD control and the resident guest helper's persistent connection."""
import array
import json
import os
import socket


def command(path, request, fd=None):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(30)
        stream.connect(str(path))
        ancillary = [] if fd is None else [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))]
        stream.sendmsg([(json.dumps(request) + "\n").encode()], ancillary)
        with stream.makefile("rb") as reader:
            result = json.loads(reader.readline(8 << 20))
        if "error" in result:
            raise RuntimeError(result)
        return result


class Guest:
    """Keep this connection alive from freeze through capture and thaw."""
    def __init__(self, path, connect_timeout=2):
        self.stream = socket.socket(socket.AF_UNIX)
        self.reader = None
        try:
            self.stream.settimeout(connect_timeout)
            self.stream.connect(str(path))
            self.stream.sendall(b"CONNECT 10555\n")
            self.reader = self.stream.makefile("rb")
            reply = self.reader.readline(256)
            if not reply.startswith(b"OK "):
                raise RuntimeError(f"vsock connect: {reply!r}")
            self.stream.settimeout(30)
        except BaseException:
            self.close()
            raise

    def call(self, op, **args):
        batch=os.environ.get('IDAX_GUEST_REPLY_BATCH','on')
        if batch not in ('on','off'):raise ValueError('IDAX_GUEST_REPLY_BATCH must be on or off')
        self.stream.sendall((json.dumps(dict(op=op, reply_batch=batch=='on', **args)) + "\n").encode())
        line=self.reader.readline(8 << 20)
        if not line:raise EOFError(f'guest {op}: transport closed')
        result = json.loads(line)
        if "error" in result:
            raise RuntimeError(f'guest {op}: {result}')
        return result

    def close(self):
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
