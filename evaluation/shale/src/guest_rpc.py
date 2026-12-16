"""Executed by guest Python inside the task root. One vsock connection per operation."""
import json
import os
from pathlib import Path
import socket
import subprocess

from guest_shell import PersistentBash, MAX_REQUEST


def main():
    options = json.loads(Path('/opt/asb-input/launch.json').read_text())
    env = dict(PATH=options['path'], HOME='/root', LANG='C.UTF-8', LC_ALL='C.UTF-8',
               TZ='UTC', TERM='dumb')
    for script in options['bootstrap']:
        subprocess.run(['bash', '-c', script], check=True, env=env, cwd=options['cwd'])
    env.update(options['env'])
    shell = PersistentBash(options['cwd'], env)
    server = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    server.bind((socket.VMADDR_CID_ANY, 4455))
    server.listen()
    print('SMOKE_READY', flush=True)
    while True:
        conn, _ = server.accept()
        with conn, conn.makefile('rb') as stream:
            try:
                req = json.loads(stream.readline(MAX_REQUEST + 1))
                if req == {'ping': True}:
                    result = shell.check()
                    result.update(kernel=os.uname().release,
                                  root=next(row for row in Path('/proc/mounts').read_text().splitlines()
                                            if row.split()[1] == '/'),
                                  params={k: (Path('/sys/module') / k.split('.')[0] / 'parameters' /
                                              k.split('.')[1]).read_text().strip() for k in options['params']})
                else:
                    result = shell.run(req['command'], req['timeout'], req.get('output_limit', 4096))
            except Exception as exc:
                result = {'error': str(exc)}
            conn.sendall(json.dumps(result).encode() + b'\n')


if __name__ == '__main__':
    main()
