"""No-model controls for the AgentENV proxy, persistent Bash and observer.

Use python3 -m evaluation.rollout.overhead from the project root. Each pair of
backend and observer runs in a separate VM with the offline-smoke image. These
are within-VM diagnostics, never independent rollout or task samples.
"""
import argparse
import asyncio
from functools import partial
import json
from pathlib import Path
from statistics import median
import sys
from time import monotonic_ns

from .backends import MAIN_BACKENDS
from .events import identity, load_campaign
from .guest_shell import OUTPUT_LIMIT
from .matrix import campaign_workload, host_identity, target_identity
from .runtime import resolve_target

ROOT = Path(__file__).resolve().parents[2]
# The formatting is a Bash builtin. No extra process or disk input is needed.
PROBES = {'ping': (None, None), 'empty': ('', 0),
          'small': ("printf '%064d' 1", 64), 'large': ("printf '%065536d' 1", 65536)}


def summary(rows):
    result = {}
    for name in PROBES:
        series = [r for r in rows if r['probe'] == name and not r['warmup']]
        if not series:
            raise ValueError('no measured observations for '+name)
        item = dict(n=len(series), stdout_bytes=PROBES[name][1])
        for metric in ('host_ns', 'rpc_ns', 'guest_ns', 'validation_ns'):
            values = [r[metric] for r in series if r[metric] is not None]
            item[metric] = (dict(min=min(values), median=median(values), max=max(values))
                            if values else None)
        result[name] = item
    return result


class Controls:
    def __init__(self, backend, policy, *, samples, warmup):
        self.backend = backend
        self.policy = policy
        self.samples = samples
        self.warmup = warmup

    async def measure(self, sid, name):
        command, size = PROBES[name]
        started = monotonic_ns()
        if command is None:
            shell = self.backend.shell
            endpoint = shell.endpoints[sid]
            state = await asyncio.to_thread(shell._rpc, sid, endpoint, {'ping': True}, 3)
            elapsed = monotonic_ns()-started
            if state['shell_pid'] != endpoint.shell_pid:
                raise ValueError('unexpected shell identity')
            return dict(probe=name, host_ns=elapsed, rpc_ns=elapsed, guest_ns=None, validation_ns=None)
        reply = await self.backend.exec(sid, dict(command=command, persistent=True, timeout=30))
        arrived = monotonic_ns()
        expected = '0'*(min(size, OUTPUT_LIMIT)-1)+'1' if size else ''
        if (reply['exit_code'] or reply['timed_out'] or reply['stderr_bytes'] or
                reply['stdout_bytes'] != size or reply['stdout'] != expected or
                reply['stdout_truncated'] != (size > OUTPUT_LIMIT)):
            raise ValueError('unexpected response to '+name)
        return dict(probe=name, host_ns=arrived-started, rpc_ns=reply['rpc_ns'],
                    guest_ns=reply['tool_wall_ns'], validation_ns=monotonic_ns()-arrived)

    async def run(self, workload, plan):
        rows = []
        started = monotonic_ns()
        sid = await self.backend.create(workload)
        available = monotonic_ns()
        try:
            names = list(PROBES)
            for i in range(self.samples+self.warmup):
                # Rotate position within each round to distribute order effects.
                shift = i % len(names)
                for name in names[shift:]+names[:shift]:
                    row = await self.measure(sid, name)
                    rows.append(dict(row, iteration=i, warmup=i < self.warmup))
            finished = monotonic_ns()
            await self.policy.milestone('before_final_retire', group_id='control',
                                        branch_id='root', generation=0)
        finally:
            await self.backend.delete(sid)
        return dict(status='PASS', scope='command-calibration', elapsed_ns=monotonic_ns()-started,
                    startup_ns=available-started, controls_ns=finished-available,
                    probe_samples=rows, controls=summary(rows))


async def main():
    sys.path.insert(0, str(ROOT/'evaluation/AgentSandboxBench/scripts'))
    from evaluation_runtime import run_case, write_json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--samples', type=int, default=32)
    parser.add_argument('--warmup', type=int, default=4)
    parser.add_argument('--backends', default=','.join(MAIN_BACKENDS))
    parser.add_argument('--profiles', default='off,light,audit')
    args = parser.parse_args()
    backends, profiles = args.backends.split(','), args.profiles.split(',')
    if not set(backends).issubset(MAIN_BACKENDS) or len(set(backends)) != len(backends):
        parser.error('expected distinct primary backends')
    if not set(profiles).issubset({'off','light','audit','calibrated'}) or len(set(profiles)) != len(profiles):
        parser.error('expected distinct observer profiles')
    if args.samples <= 0 or args.warmup < 0:
        parser.error('samples must be positive and warmup non-negative')
    meta, _ = load_campaign(ROOT/'evaluation/workloads/campaigns/offline-smoke/campaign.json')
    target = json.loads(args.target.read_text()) if args.target else {}
    overrides = target.pop('backends', {})
    args.output.mkdir(parents=True, exist_ok=False)
    host = host_identity()
    rows = []
    for index, profile in enumerate(profiles):
        shift = index % len(backends)
        for name in backends[shift:]+backends[:shift]:
            current = resolve_target(name, {**target, **overrides.get(name, {}), 'drop_host_caches': False})
            case = dict(backend=name, monitor_profile=profile, build_id=current['build_id'],
                        host_id=identity(host), config_id=target_identity(name, current, meta))
            directory = args.output/f'{name}-{profile}'
            result = await run_case(case, campaign_workload(meta), dict(mode='diagnostic'),
                                    current, directory,
                                    engine_factory=partial(Controls, samples=args.samples, warmup=args.warmup))
            row = dict(case, **{k: result.get(k) for k in ('status','error','controls','elapsed_ns',
                       'observer_elapsed_ns','controls_ns','startup_ns','service_cleanup')})
            rows.append(row)
            write_json(args.output/'summary.json', dict(scope='command-calibration', samples=args.samples,
                       warmup=args.warmup, host=host, image=meta['image'], probes=PROBES, cases=rows))
            print(name, profile, result['status'], result.get('error',''), flush=True)
            if not result['service_cleanup']['verified']:
                return 1
    return int(any(r['status'] != 'PASS' for r in rows))


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
