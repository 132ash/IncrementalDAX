"""Private AgentENV/OverlayBD instance for isolated comparisons."""
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())


class OverlayBD:
    def __init__(self, work, raw, io_engine=0, packed=None, binary=None, cpu_affinity=None):
        self.work, self.devices = work, []
        self.socket_dir = tempfile.TemporaryDirectory(prefix='idax-cmp-')
        self.socket = Path(self.socket_dir.name) / 'ublk.sock'
        self.log = (work / 'ublk.log').open('w')
        self.config = work / 'global.json'
        self.config.write_text(json.dumps(dict(
            ioEngine=io_engine, registryFsVersion='v2', enableAudit=False,
            logPath=str(work / 'overlaybd.log'),
            cacheConfig=dict(cacheType='file', cacheDir=str(work / 'cache'), cacheSizeGB=1),
            download=dict(enable=False))))
        if packed is None:
            packed = work / 'packed'
            subprocess.run([str(ROOT / 'target/release/comparison-overlaybd-fixture'),
                            'pack', str(raw), str(packed)], check=True)
        binary = binary or ROOT / 'build/agentenv-durable-target/release/uvm-ublk-daemon'
        command = ['sudo', '-n']
        if cpu_affinity:
            command += ['taskset', '-c', ','.join(map(str, cpu_affinity))]
        self.process = subprocess.Popen([*command, str(binary),
            '--socket-path', str(self.socket), '--global-config', str(self.config),
            '--resize-global-config', str(self.config), '--metrics-listen-addr', '',
            '--log-level', 'warn'], stdout=self.log, stderr=subprocess.STDOUT)
        try:
            for _ in range(300):
                if self.socket.exists():
                    subprocess.run(['sudo', '-n', 'chown', str(os.getuid()), str(self.socket)], check=True)
                    break
                if self.process.poll() is not None:
                    raise RuntimeError((work / 'ublk.log').read_text())
                time.sleep(.1)
            else:
                raise TimeoutError('private ublk daemon startup')
            response = self.call(dict(kind='create_overlaybd_runtime_device',
                source_image_config=str(packed / 'image.json'), global_config=str(self.config),
                runtime_dir=str(work / 'active'), read_only=False, runtime_upper_mode='logStructured',
                requested_virtual_size=None, known_source_virtual_size=raw.stat().st_size))
            self.dev_id, self.device = response['dev_id'], Path(response['device_path'])
            self.devices.append(self.dev_id)
            subprocess.run(['sudo', '-n', 'chown', str(os.getuid()), str(self.device)], check=True)
        except Exception:
            self.close()
            raise

    def call(self, message):
        def receive(n):
            data = bytearray()
            while len(data) < n:
                part = sock.recv(n - len(data))
                if not part:
                    raise EOFError('daemon closed RPC')
                data.extend(part)
            return data
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(120)
            sock.connect(str(self.socket))
            data = json.dumps(message).encode()
            sock.sendall(struct.pack('!I', len(data)) + data)
            result = json.loads(receive(struct.unpack('!I', receive(4))[0]))
        if result['status'] in ('error', 'terminal_error', 'invalid_request'):
            raise RuntimeError(result)
        return result

    def checkpoint(self, generation):
        return self.call(dict(kind='restack_snapshot', dev_id=self.dev_id,
                             output_layer_path=str(self.work / f'sealed-{generation}.data')))

    def close(self):
        try:
            if self.process.poll() is None and self.socket.exists():
                for dev_id in self.devices:
                    self.call(dict(kind='delete', dev_id=dev_id))
                self.devices.clear()
                self.call(dict(kind='shutdown'))
                self.process.wait(timeout=20)
        finally:
            if self.process.poll() is None:
                subprocess.run(['sudo', '-n', 'kill', '-TERM', str(self.process.pid)], check=False)
                self.process.wait(timeout=20)
            self.log.close()
            self.socket_dir.cleanup()
