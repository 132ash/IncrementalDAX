"""Opt-in native fault injection. Simulate the disk reserve while a guest is live."""
import argparse
import asyncio
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.rollout.matrix import campaign_workload
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.rollout.vm.diagnostics import diagnostic_args, diagnostic_target, smoke_campaign


async def exercise(name, target, workload, output):
    runner = load_asb_runtime()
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
            return SimpleNamespace(free=runner.RESERVE_BYTES-1)
        return disk_usage(path)

    with patch('evaluation_runtime.shutil.disk_usage', controlled_space):
        row = await runner.run_case(dict(backend=name), workload, dict(mode='diagnostic'),
                                    target, output, engine_factory=Probe)
    if (not fired.is_set() or row['status'] != 'FAIL' or
            'reserve reached during rollout' not in row.get('error','') or
            not row['service_cleanup']['verified'] or not row['service_cleanup']['credentials_removed']):
        raise RuntimeError('unexpected failure or residue, inspect '+str(output/'result.json'))
    print(name, 'PASS', row['error'], flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    args = diagnostic_args(parser)
    workload = campaign_workload(smoke_campaign())
    for name in args.backends:
        await exercise(name, diagnostic_target(args, name), workload, args.output/name)


if __name__ == '__main__':
    asyncio.run(main())
