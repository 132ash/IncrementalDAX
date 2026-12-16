"""Coordinate independent upstream captures. Never overlap performance runs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import select
import socket
import socketserver
import subprocess
import threading

from evaluation.rollout.backends import UPSTREAM, get_profile
from evaluation.rollout.runtime import load_asb_runtime

HERE = Path(__file__).resolve().parent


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('groups', nargs='+', help='pdf-tvcache-01, cython-bpo-01, etc.')
    parser.add_argument('--batch', default='b16')
    parser.add_argument('--jobs', type=int, choices=range(1, 6), default=3)
    parser.add_argument('--provider', choices=('epcc', 'deepseek'), default='epcc')
    args = parser.parse_args()
    if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]*', args.batch):
        parser.error('invalid batch')
    out = HERE / '.artifacts' / args.batch
    key = args.provider.upper() + '_API_KEY'
    if not os.environ.get(key) or os.geteuid():
        parser.error('run with sudo --preserve-env=' + key)
    if len(set(args.groups)) != len(args.groups):
        parser.error('duplicate sampling group')
    runtime = load_asb_runtime()
    from backend_profiles import ksm_lease
    env = dict(os.environ, BRANCH_BATCH=args.batch, BRANCH_PROVIDER=args.provider)
    (out / 'logs').mkdir(parents=True, exist_ok=True)
    for group in args.groups:
        if not re.fullmatch('(pdf|cython)-(tvcache|beam|bpo)-[0-9]+', group):
            parser.error('invalid group ' + group)
        if (out / 'logs' / (group + '.log')).exists():
            parser.error('attempt already exists ' + group)
        plan = subprocess.check_output([HERE/'run.sh', 'plan', *group.split('-')], env=env)
        if json.loads(plan)['missing']:
            parser.error('missing inputs ' + group)
    # Hold the existing project-wide lock and KSM lease for the whole group.
    # The children validate the inherited descriptor and watch both disk reserves.
    def capture(group):
        print('start', group, flush=True)
        with (out / 'logs' / (group + '.log')).open('xb') as log:
            job = subprocess.run([HERE/'run.sh', 'sample', *group.split('-')], stdout=log,
                                 stderr=subprocess.STDOUT, pass_fds=(fd,),
                                 env=dict(env, ASB_SAMPLING_LOCK_FD=str(fd)))
        print('finished', group, job.returncode, flush=True)
        return job.returncode
    with runtime.writer_lock() as fd, ksm_lease(get_profile(UPSTREAM, fair=True)):
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            codes = list(pool.map(capture, args.groups))
    return int(any(codes))


if __name__ == '__main__':
    raise SystemExit(main())
