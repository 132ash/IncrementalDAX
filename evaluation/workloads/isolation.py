"""Isolate the sandbox network from the provider client during online sampling."""
from concurrent.futures import ThreadPoolExecutor
import os
import select
import socket
import socketserver
import subprocess
import threading


class RegistryRelay(socketserver.BaseRequestHandler):
    """Bridge the prepared image registry's fixed loopback address only."""
    address = ('127.0.0.1', 15000)

    def handle(self):
        try:
            with socket.create_connection(self.address, timeout=15) as upstream:
                streams = (self.request, upstream)
                while True:
                    ready, _, _ = select.select(streams, [], [], 90)
                    if not ready:
                        return
                    for src in ready:
                        chunk = src.recv(65536)
                        if not chunk:
                            return
                        (upstream if src is self.request else self.request).sendall(chunk)
        except OSError:
            return


def isolate_service(workers):
    """Keep the provider's HTTP workers on the host. Only loopback is up for AgentENV.

    A fresh sampler process owns this namespace for its entire lifetime. The
    standard asyncio executor, service, CLI and guests all start after unshare.
    """
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="provider")
    ready = threading.Barrier(workers+1, timeout=10)
    jobs = [pool.submit(ready.wait) for _ in range(workers)]
    ready.wait()
    for job in jobs:
        job.result()
    host = os.readlink('/proc/thread-self/ns/net')
    # The accept socket belongs to the new namespace, but the handler threads
    # must open their connections on the host. Exit with the sampler process.
    relay = threading.Event()
    def serve():
        if relay.wait(10):
            registry.serve_forever()

    threading.Thread(target=serve, name='registry', daemon=True).start()
    os.unshare(os.CLONE_NEWNET)
    subprocess.run(['ip', 'link', 'set', 'lo', 'up'], check=True, env={'PATH': os.defpath+':/usr/sbin'})
    if os.readlink('/proc/thread-self/ns/net') == host:
        raise RuntimeError("failed to isolate sampling network")
    registry = socketserver.ThreadingTCPServer(RegistryRelay.address, RegistryRelay)
    registry.daemon_threads = True
    relay.set()
    return pool


def require_offline():
    """Only admit the isolated audit namespace. No login mount, host home or external network."""
    from pathlib import Path
    import shutil
    from evaluation.workloads.runner.events import check
    check(os.environ.get("HOME") == "/empty" and not any(os.environ.get(k) for k in
          ("CODEX_HOME", "EPCC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY"))
          and not Path("/empty/.codex").exists() and not Path("/root/.codex").exists()
          and not list(Path("/home").glob("*/.codex")) and not shutil.which("codex")
          and {name for _, name in socket.if_nameindex()} == {"lo"}, "use the isolated rollout audit entry")
