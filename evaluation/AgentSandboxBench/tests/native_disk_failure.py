"""Opt-in native fault injection. Simulate the disk reserve while a guest is live."""
import argparse
import asyncio
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from evaluation_runtime import RESERVE_BYTES, run_case
from evaluation.rollout.backends import MAIN_BACKENDS, backend_options, diagnostic_args
from evaluation.rollout.events import load_campaign
from evaluation.rollout.matrix import campaign_workload
from evaluation.rollout.runtime import resolve_target


async def exercise(name, target, workload, output):
    fired = asyncio.Event()
    disk_usage = shutil.disk_usage

    class Probe:
        def __init__(self, backend, policy):
            self.vm = backend

        async def run(self, workload, plan):
            sid = await self.vm.create(workload)
            try:
                receipt = await self.vm.snapshot(sid)
                try:
                    fired.set()
                    await self.vm.exec(sid, dict(command='sleep 5', timeout=10, persistent=True))
                finally:
                    await self.vm.delete_snapshot(receipt)
            finally:
                await self.vm.delete(sid)
            raise AssertionError('disk guard failed to interrupt the run')

    def controlled_space(path):
        if fired.is_set():
            return SimpleNamespace(free=RESERVE_BYTES-1)
        return disk_usage(path)

    target = resolve_target(name, dict(target, drop_host_caches=False))
    with patch('evaluation_runtime.shutil.disk_usage', controlled_space):
        row = await run_case(dict(backend=name), workload, dict(mode='diagnostic'), target,
                             output, engine_factory=Probe)
    if (not fired.is_set() or row['status'] != 'FAIL' or
            'reserve reached during rollout' not in row.get('error','') or
            not row['service_cleanup']['verified'] or not row['service_cleanup']['credentials_removed']):
        raise RuntimeError('unexpected failure or residue, inspect '+str(output/'result.json'))
    print(name, 'PASS', row['error'], flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--backends', default=','.join(MAIN_BACKENDS))
    args = diagnostic_args(parser)
    target = json.loads(args.target.read_text())
    meta, _ = load_campaign(Path(__file__).resolve().parents[2]/'workloads/campaigns/offline-smoke/campaign.json')
    for name in args.backends.split(','):
        await exercise(name, backend_options(target, name, args), campaign_workload(meta), args.output/name)


if __name__ == '__main__':
    asyncio.run(main())
