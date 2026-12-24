"""Query the IDAX control socket for version and file-page diagnostics."""
import json
import socket


def control(path,request):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(30);stream.connect(str(path));stream.sendall((json.dumps(request)+'\n').encode())
        with stream.makefile('rb') as reader:value=json.loads(reader.readline(8<<20))
    if 'error' in value:raise RuntimeError(value['error'])
    return value
