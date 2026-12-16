"""Rehearse one frozen graph in memory. Never run commands or emit a performance receipt."""
import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

from evaluation.ablation.audit import _audit_graph
from evaluation.branching.audit import _decisions
from evaluation.rollout.backends import UPSTREAM
from evaluation.rollout.dag_report import CHECKPOINT_PAUSE_NS
from evaluation.rollout.diagnostics import captured_feedback
from evaluation.rollout.events import check, feedback, identity, load_campaign, observation
from evaluation.rollout.replay import engine
from evaluation.rollout.replay.parent import audit_replacements


class Branches:
    """An allocation barrier must open without a fifth slot or a live BPO trunk."""
    ablation = True
    session = SimpleNamespace(profile={})

    def __init__(self, meta, events):
        self.mode = meta['strategy']
        self.sandbox_ids, self.live, self.snapshots = {}, {}, {}
        self.widths = Counter(e['payload']['checkpoint_id'] for e in events if e['kind'] == 'FORK')
        self.initial = asyncio.Barrier(4 if self.mode == 'beam-search' else 1)
        self.trunk = False

    def allocate(self, snapshot):
        sid = len(self.sandbox_ids) + 1
        self.sandbox_ids[sid] = f'test-{sid}'
        self.live[sid] = snapshot
        return sid

    async def create(self, workload):
        await self.initial.wait()
        return self.allocate(None)

    async def rollout_snapshot(self, sid, event, row):
        start = time.monotonic_ns()
        cut = event['payload']['checkpoint_id']
        snapshot = 'test-' + cut
        check(sid in self.live and snapshot not in self.snapshots, 'wrong save owner')
        self.snapshots[snapshot] = asyncio.Barrier(self.widths[cut] + int(self.mode == 'oracle-tvcache'))
        row.update(checkpoint_id=cut, sandbox_id=self.sandbox_ids[sid], snapshot_id=snapshot,
                   create_start_ns=start, create_ns=time.monotonic_ns() - start)
        return snapshot

    async def fork(self, snapshot):
        gate = self.snapshots[snapshot]
        if self.mode == 'bpo':
            check(not self.live, 'BPO restored before trunk exit')
            if not self.trunk:
                self.trunk = True
                return self.allocate(snapshot)
        await gate.wait()
        return self.allocate(snapshot)

    async def delete(self, sid):
        del self.live[sid]

    async def delete_snapshot(self, snapshot):
        check(snapshot not in self.live.values(), 'snapshot still in use')
        del self.snapshots[snapshot]


class Recorded(engine.Replay):
    clipped = 0

    async def command(self, key, p, *, tool=True):
        check(self.vms[key] in self.backend.live, 'command outside branch')
        if not tool:
            code = 1 - p['score'] if 'score' in p else p['verifier']['exit_code']
            return dict(exit_code=code, stdout='', stderr='')
        expected = p['expected']
        text = self.original_feedback.get(p['feedback_id'])
        check(text is not None and identity(text) == p['feedback_id'], 'missing recorded feedback')
        data = text.encode()
        prefix = f"exit_code={expected['exit_code']}\nstdout:\n".encode()
        delimiter = b'\nstderr:\n'
        end = len(prefix) + expected['stdout_bytes']
        size = end + len(delimiter) + expected['stderr_bytes']
        if (expected.get('stdout_truncated') or expected.get('stderr_truncated')
                or size > self.meta['budgets'].get('max_tool_output_bytes', 4096)):
            # Clipped text cannot recover the original streams. Keep the frozen
            # stream digests and still compare the journal's visible text.
            self.clipped += 1
            return dict(recorded=expected, visible=text)
        check(len(data) == size and data.startswith(prefix) and data[end:].startswith(delimiter),
              'invalid feedback framing')
        out = dict(exit_code=expected['exit_code'], signal=expected['signal'], timed_out=expected.get('timed_out', False),
                   stdout=data[len(prefix):end].decode(), stderr=data[end + len(delimiter):].decode())
        if 'shell_state_id' in expected:
            out['shell_state_id'] = expected['shell_state_id']
        return out


async def rehearse(campaign, journal):
    meta, events = campaign
    backend = Branches(meta, events)
    replay = Recorded(backend, campaign, wait='zero', parent_policy='restore', original_feedback=journal,
                      measure_rewards=True, checkpoint_pause_ns=CHECKPOINT_PAUSE_NS)
    with (patch.object(engine, 'observation', lambda r: r['recorded'] if 'recorded' in r else observation(r)),
          patch.object(engine, 'feedback', lambda r, n: r['visible'] if 'visible' in r else feedback(r, n))):
        result = await asyncio.wait_for(replay.run({}), 30)
    check(result['strict_equivalent'] and not backend.live and not backend.snapshots
          and all(e['reward_matches_capture'] for e in result['events'] if e['kind'] == 'VERIFY'),
          'recorded replay differs')
    result.update(backend=UPSTREAM, rollout_start_monotonic_ns=replay.origin,
                  vmm_ksm_states=[dict(sandbox_id=name, pid=i) for i, name in backend.sandbox_ids.items()])
    audit_replacements(result, meta['strategy'])
    _audit_graph(result, events)
    _decisions(events, result['events'])
    return dict(simulation=True, campaign=meta['campaign_id'], events=len(events), clipped=replay.clipped,
                tools=result['returned_tools'], checks=sum(e['kind'] == 'SCORE' for e in events),
                restores=result['physical_restores'], terminals=result['verified_rollouts'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('campaign', type=Path)
    parser.add_argument('--source', type=Path, help='original frozen campaign for an offline TVCache graph')
    args = parser.parse_args()
    campaign = load_campaign(args.campaign)
    journal = captured_feedback(args.source or args.campaign, campaign[1])
    print(json.dumps(asyncio.run(rehearse(campaign, journal))))
