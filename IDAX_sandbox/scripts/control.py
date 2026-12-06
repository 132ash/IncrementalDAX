"""Internal FD control and the resident guest helper's persistent connection."""
import array
import json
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
    def __init__(self, path):
        self.stream = socket.socket(socket.AF_UNIX)
        self.stream.settimeout(2)
        self.stream.connect(str(path))
        self.stream.sendall(b"CONNECT 10555\n")
        self.reader = self.stream.makefile("rb")
        reply = self.reader.readline(256)
        if not reply.startswith(b"OK "):
            self.close()
            raise RuntimeError(f"vsock connect: {reply!r}")
        self.stream.settimeout(30)

    def call(self, op, **args):
        self.stream.sendall((json.dumps(dict(op=op, **args)) + "\n").encode())
        line=self.reader.readline(8 << 20)
        if not line:raise EOFError(f'guest {op}: transport closed')
        result = json.loads(line)
        if "error" in result:
            raise RuntimeError(f'guest {op}: {result}')
        return result

    def close(self):
        self.reader.close()
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
