"""Disposable process only. Confirm that the service gets just lo and a local registry."""
import json
import os
import socket
import subprocess
import urllib.request

from evaluation.branching.sample_groups import isolate_service
from evaluation.rollout.events import check


def network():
    return os.readlink('/proc/thread-self/ns/net')


def main():
    check(os.geteuid() == 0, 'run in a fresh privileged process')
    host = network()
    with socket.socket() as other:
        other.bind(('127.0.0.1', 0))
        other.listen()
        with isolate_service(4) as pool:
            check(network() != host and pool.submit(network).result() == host, 'wrong network')
            with socket.socket() as test:
                check(test.connect_ex(other.getsockname()) != 0, 'unexpected access to host')
            interfaces = [i['ifname'] for i in json.loads(subprocess.check_output(['ip','-j','link']))]
            with urllib.request.urlopen('http://127.0.0.1:15000/v2/', timeout=5) as resp:
                check(resp.status == 200 and interfaces == ['lo'], 'wrong registry or interfaces')
                print(json.dumps(dict(status='PASS', interfaces=interfaces, private_network=True,
                                      provider_host_network=True, registry_status=resp.status,
                                      host_port_blocked=True)))


if __name__ == '__main__':
    main()
