"""Run a no-model continuity and isolation test on each native AgentENV stack.

Run from the repository root with python3 -m evaluation.rollout.snapshot_acceptance.
Uses the same pinned input as offline-smoke. All state probes are diagnostic.
"""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

from .backends import GUEST_LIMITS, MAIN_BACKENDS, UPSTREAM, backend_options, diagnostic_args
from .events import load_campaign
from .matrix import campaign_workload
from .runtime import resolve_target

ROOT = Path(__file__).resolve().parents[2]

SETUP = r"""
mkdir -p /tmp/probe && cd /tmp/probe &&
python3 -m venv --without-pip env && source env/bin/activate &&
marker=kept && printf 'one\ntwo\nthree\n' > stream &&
exec 8<stream && read -r line <&8 && test "$line" = one || exit 7
cat > counter.py <<'END'
import mmap, socket, sys
s = socket.socket(socket.AF_UNIX)
if sys.argv[1] == 'server':
    memory = mmap.mmap(-1, 4096)
    s.bind('socket')
    s.listen(2)
    while True:
        conn, _ = s.accept()
        with conn:
            memory[0] += 1
            conn.sendall(str(memory[0]).encode())
else:
    s.connect('socket')
    print(s.recv(16).decode())
END
python counter.py server >service.log 2>&1 &
for n in {1..100}; do test -S socket && break; sleep .01; done
python counter.py client
"""
STEP = r"""
test "$PWD" = /tmp/probe && test "$marker" = kept &&
test "$VIRTUAL_ENV" = "$PWD/env" && read -r line <&8 &&
printf '%s ' "$line" && python counter.py client
"""

# Only the diagnostic VM walks /proc. Do not open a second connection to the
# helper while the native broker owns the transaction connection.
TOOLS = r"""
(
    set -e
    test "$(ls -1 /agentenv)" = $'bin\nenvd\npivot-init\ntools-drive-version'
    test "$(ls -1 /agentenv/bin)" = busybox
)
"""
LIMITS = '( set -e\n' + ''.join(
    f'test "$(cat {path})" = "{value}"\n' for path, value in GUEST_LIMITS.values()
) + ')\n'
HELPER = r"""
(
    test -c /dev/idax-control && grep -Fxq 'IDAX helper ready' /run/idax-helper.log || exit 1
    count=0
    for p in /proc/[0-9]*; do
        [[ $p/exe -ef $p/fd/9 ]] || continue
        [[ $(stat -Lc %d "$p/exe") == $(stat -Lc %d /agentenv/envd) ]] || exit 2
        for f in "$p"/fd/*; do
            if [[ $f -ef /dev/idax-control ]]; then count=$((count + 1)); break; fi
        done
    done
    [[ $count == 1 ]]
)
"""


class Probe:
    def __init__(self, backend, _monitor):
        self.vm = backend
        self.checks = []

    async def check(self, sid, name, script, expected=''):
        result = await self.vm.exec(sid, dict(command=script, persistent=True, timeout=30))
        if result['exit_code'] or result['stdout'] != expected:
            raise AssertionError(f'{name}: {result!r}')
        self.checks.append(name)

    async def run(self, workload, plan):
        start = time.monotonic_ns()
        native = self.vm.session.profile['storage_mode'] == 'idax'
        integrated = self.vm.session.profile['build_flavor'] == 'integrated'
        try:
            parent = await self.vm.create(workload)
            await self.check(parent, 'tools directory', TOOLS)
            if integrated:
                await self.check(parent, 'guest limits', LIMITS)
            if native:
                await self.check(parent, 'native helper', HELPER)
            await self.check(parent, 'setup', SETUP, '1\n')
            saved = await self.vm.snapshot(parent)
            await self.check(parent, 'continue', STEP + 'echo parent >private\n', 'two 2\n')
            first = await self.vm.fork(saved)
            await self.check(first, 'first', 'test ! -e private || exit 4\n' + STEP + 'echo first >private\n', 'two 2\n')
            await self.check(parent, 'parent isolation', 'cat private', 'parent\n')
            await self.vm.delete(parent)
            second = await self.vm.fork(saved)
            await self.check(second, 'second', 'test ! -e private || exit 4\n' + STEP + 'echo second >private\n', 'two 2\n')
            await self.check(first, 'sibling isolation', 'cat private', 'first\n')
            descendant = await self.vm.snapshot(first)
            await self.vm.delete(first)
            grandchild = await self.vm.fork(descendant)
            await self.check(grandchild, 'restored tools directory', TOOLS)
            if integrated:
                await self.check(grandchild, 'restored guest limits', LIMITS)
            if native:
                await self.check(grandchild, 'restored native helper', HELPER)
            await self.check(grandchild, 'grandchild', STEP + 'cat private\n', 'three 3\nfirst\n')
            await self.check(second, 'independent service', STEP + 'cat private\n', 'three 3\nsecond\n')
            timeout = await self.vm.exec(grandchild, dict(command='sleep 5', timeout=.1, persistent=True))
            if not timeout['timed_out'] or timeout['exit_code'] != 124:
                raise AssertionError('foreground cancellation failed')
            self.checks.append('foreground timeout')
            task = asyncio.create_task(self.vm.exec(second, dict(command='sleep 3', timeout=10, persistent=True)))
            await asyncio.sleep(.1)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                self.checks.append('controller cancellation')
            else:
                raise AssertionError('controller cancellation failed')
        finally:
            for sid in list(self.vm.live):
                await self.vm.delete(sid)
            for handle in reversed(list(self.vm.snapshots)):
                await self.vm.delete_snapshot(handle)
        return dict(status='PASS', checks=self.checks, elapsed_ns=time.monotonic_ns()-start)


async def main():
    sys.path.insert(0, str(ROOT/'evaluation/AgentSandboxBench/scripts'))
    from evaluation_runtime import run_case
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--backends', default=','.join((*MAIN_BACKENDS, UPSTREAM)))
    args = diagnostic_args(parser)
    target = json.loads(args.target.read_text())
    meta, _ = load_campaign(ROOT/'evaluation/workloads/campaigns/offline-smoke/campaign.json')
    for index, name in enumerate(args.backends.split(',')):
        case = dict(backend=name, monitor_profile='light')
        result = await run_case(case, campaign_workload(meta), dict(mode='diagnostic'),
                                resolve_target(name, dict(backend_options(target, name, args), drop_host_caches=False)),
                                args.output/f'{index:02d}-{name}', engine_factory=Probe)
        print(name, result['status'], result.get('error', result.get('checks')), flush=True)
        if result['status'] != 'PASS':
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
