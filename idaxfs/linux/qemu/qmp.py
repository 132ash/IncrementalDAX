"""Small synchronous QMP transport, including SCM_RIGHTS descriptor transfer."""
import array
import json
import socket


class QMPError(RuntimeError):
    pass


class QMP:
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(30)
        self.socket.connect(str(path))
        self.stream = self.socket.makefile("rb")
        self._receive()
        self.execute("qmp_capabilities")

    def _receive(self):
        while True:
            line = self.stream.readline()
            if not line:
                raise QMPError("QMP connection closed")
            response = json.loads(line)
            if "event" not in response:
                return response

    def execute(self, command, arguments=None, fd=None):
        data = (json.dumps({"execute": command, "arguments": arguments or {}}) + "\n").encode()
        if fd is None:
            self.socket.sendall(data)
        else:
            sent = self.socket.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                               array.array("i", [fd]))])
            if sent < len(data):
                self.socket.sendall(data[sent:])
        response = self._receive()
        if "error" in response:
            raise QMPError(response["error"]["desc"])
        return response.get("return")

    def close(self):
        self.stream.close()
        self.socket.close()
