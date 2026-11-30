"""Small synchronous QMP transport, including SCM_RIGHTS descriptor transfer."""
import array
import json
import socket
import time
import threading


class QMPError(RuntimeError):
    pass


class QMP:
    def __init__(self, path):
        self.lock=threading.Lock()
        self.sequence=0
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(30)
        self.socket.connect(str(path))
        self.stream = self.socket.makefile("rb")
        self._receive()
        self.execute("qmp_capabilities")

    def _receive(self):
        wait_ns=decode_ns=0
        while True:
            start=time.perf_counter_ns()
            line = self.stream.readline()
            read=time.perf_counter_ns()
            wait_ns+=read-start
            if not line:
                raise QMPError("QMP connection closed")
            response = json.loads(line)
            decode_ns+=time.perf_counter_ns()-read
            if "event" not in response:
                self.receive_timing=dict(wait_ns=wait_ns,decode_ns=decode_ns)
                return response

    def execute(self, command, arguments=None, fd=None):
        queued=time.perf_counter_ns()
        with self.lock:
            acquired=time.perf_counter_ns()
            value=self._execute(command,arguments,fd)
            self.last_timing["lock_wait_ns"]=acquired-queued
            return value

    def _execute(self, command, arguments=None, fd=None):
        started = time.perf_counter_ns()
        self.sequence+=1
        data = (json.dumps({"execute": command, "arguments": arguments or {}, "id":self.sequence},separators=(",",":")) + "\n").encode()
        encoded = time.perf_counter_ns()
        if fd is None:
            self.socket.sendall(data)
        else:
            sent = self.socket.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                               array.array("i", [fd]))])
            if sent < len(data):
                self.socket.sendall(data[sent:])
        sent_at = time.perf_counter_ns()
        response = self._receive()
        received = time.perf_counter_ns()
        self.last_timing = dict(encode_ns=encoded-started, send_ns=sent_at-encoded,
            receive_ns=received-sent_at, total_ns=received-started, request_bytes=len(data),**self.receive_timing)
        if response.get("id")!=self.sequence:
            raise QMPError("QMP response identity mismatch")
        if "error" in response:
            raise QMPError(response["error"]["desc"])
        return response.get("return")

    def close(self):
        self.stream.close()
        self.socket.close()
