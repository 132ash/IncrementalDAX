"""Match upstream pivot-init for the empty hosts file on the reviewed PDF.js image."""
from hashlib import sha256

from evaluation.workloads.runner.events import canonical

GRAPH = "ee1e29b8165f0eab7482fab8eda7f1c305176726578f1b72819f2d144189e96c"

# Guest bootstrap only. Refuse symlinks and existing records. DNS stays disabled.
INSTALL = r"""set -eu
test -f /etc/hosts && test ! -L /etc/hosts && test ! -s /etc/hosts || exit 1
printf '%s\n' '127.0.0.1 localhost' '::1 localhost' > /etc/hosts
test "$(cat /etc/hosts)" = "$(printf '%s\n' '127.0.0.1 localhost' '::1 localhost')"
test "$(RES_OPTIONS=attempts:0 getent ahostsv4 localhost | awk 'NR==1 {print $1}')" = 127.0.0.1"""
DIGEST = sha256(INSTALL.encode()).hexdigest()


def inherited(graph):
    return (graph.get("task") == "pdf" and graph.get("continued_from") == GRAPH
            and graph.get("strategy") in ("rollout-patr", "rollout-tvcache"))


def applies(graph):
    return (graph.get("task") == "pdf" and graph.get("digests_only") is True
            and (graph.get("digest") == GRAPH or inherited(graph)))


def receipt():
    return canonical(dict(graph=GRAPH, empty_hosts_sha256=DIGEST)) + b"\n"
