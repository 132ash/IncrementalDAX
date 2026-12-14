import asyncio
from collections import Counter
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from rollout_engine import RolloutEngine


class MockBackend:
    def __init__(self):self.calls=[];self.serial=0;self.live={};self.snaps={}
    def name(self,prefix):self.serial+=1;return prefix+str(self.serial)
    async def create(self,workload):
        sid=self.name('vm');self.live[sid]=[];self.calls.append(('create',sid));return sid
    async def exec(self,sid,step):
        await asyncio.sleep(step.get('delay',0));self.live[sid].append(step['id']);self.calls.append(('exec',sid,step['id']))
        if step.get('fail'):raise RuntimeError('injected tool failure')
        return dict(exit_code=0,stdout='/'.join(self.live[sid]),tool_wall_ns=5)
    async def snapshot(self,sid):
        snap=self.name('snapshot');self.snaps[snap]=list(self.live[sid]);self.calls.append(('snapshot',sid,snap));return snap
    async def fork(self,snap):
        sid=self.name('vm');self.live[sid]=list(self.snaps[snap]);self.calls.append(('fork',snap,sid));return sid
    async def delete(self,sid):self.calls.append(('delete',sid));del self.live[sid]
    async def delete_snapshot(self,snap):self.calls.append(('delete_snapshot',snap));del self.snaps[snap]


WORKLOAD=dict(spec=dict(task_id='fixture'),steps=[dict(id='a',command='a'),dict(id='b',command='b')],setup_checkpoint_step=1)


class RolloutTests(unittest.IsolatedAsyncioTestCase):
    async def test_cold_final_retire_is_observed_with_completed_live_guest(self):
        backend=MockBackend();seen=[]
        class Monitor:
            async def milestone(self,label):
                seen.append((label,{sid:list(steps) for sid,steps in backend.live.items()}))
                return dict(monitor_pause_ns=1)
        result=await RolloutEngine(backend,monitor=Monitor()).run(WORKLOAD,dict(mode='cold-grpo',group_size=2))
        self.assertEqual(result['status'],'PASS')
        labels=dict(seen);self.assertEqual(len(labels['after_fork_ready']),2)
        self.assertEqual(len(labels['before_final_retire']),2)
        self.assertTrue(all(steps==['a','b'] for steps in labels['before_final_retire'].values()))
        self.assertEqual(labels['all_done'],{})

    async def run_mode(self,plan):
        backend=MockBackend();engine=RolloutEngine(backend);result=await engine.run(WORKLOAD,plan)
        self.assertEqual(result['status'],'PASS',result.get('error'))
        self.assertFalse(backend.live);self.assertFalse(backend.snaps)
        return backend,result

    async def test_grpo_exact_lifecycle_counts(self):
        for mode,expected in [('cold-grpo',dict(create=3,exec=6,delete=3)),
                              ('setup-prefix-grpo',dict(create=1,exec=4,snapshot=1,fork=3,delete=4,delete_snapshot=1))]:
            backend,result=await self.run_mode(dict(mode=mode,group_size=3))
            self.assertEqual(Counter(r[0] for r in backend.calls),Counter(expected))
            self.assertEqual(result['completed_rollouts'],3)

    async def test_tree_retires_fast_leaf_before_slow_sibling(self):
        backend,result=await self.run_mode(dict(mode='bpo-tree',nodes=[dict(id='root',steps=[dict(id='r',command='r')]),
            dict(id='fast',parent='root',steps=[dict(id='fast',command='f')]),
            dict(id='slow',parent='root',steps=[dict(id='slow',command='s',delay=.01)])]))
        counts=Counter(r[0] for r in backend.calls)
        self.assertEqual(counts,dict(create=1,exec=3,snapshot=1,fork=2,delete=3,delete_snapshot=1))
        fast=next(r[1] for r in backend.calls if r[0]=='exec' and r[2]=='fast')
        self.assertLess(backend.calls.index(('delete',fast)),next(i for i,r in enumerate(backend.calls) if r[0]=='exec' and r[2]=='slow'))
        with self.assertRaises(ValueError):RolloutEngine.validate_tree([dict(id='a',parent='b'),dict(id='b',parent='a')])

    async def test_tcg_hits_and_real_lru_deletion(self):
        steps=WORKLOAD['steps']
        backend,result=await self.run_mode(dict(mode='online-tvcache',tcg_max_snapshots=1,
            trajectories=[dict(steps=steps),dict(steps=steps,arrival_ns=20000000)]))
        self.assertEqual(result['cache_hits'],2)
        self.assertEqual(Counter(r[0] for r in backend.calls),dict(create=1,exec=2,snapshot=2,delete_snapshot=2,delete=1))
        first_snapshot=next(r[2] for r in backend.calls if r[0]=='snapshot')
        self.assertLess(backend.calls.index(('delete_snapshot',first_snapshot)),next(i for i,r in enumerate(backend.calls) if r[0]=='delete'))

    async def test_tcg_divergence_restores_snapshot(self):
        backend,result=await self.run_mode(dict(mode='online-tvcache',tcg_max_snapshots=4,
            trajectories=[dict(steps=WORKLOAD['steps']),dict(steps=[WORKLOAD['steps'][0],dict(id='c',command='c')],arrival_ns=20000000)]))
        self.assertEqual(Counter(r[0] for r in backend.calls),dict(create=1,exec=3,snapshot=3,fork=1,delete=2,delete_snapshot=3))
        self.assertEqual(result['cache_hits'],1)

    async def test_tcg_reuses_requests_across_labels_but_validates_each_oracle(self):
        first=dict(id='first',command='a')
        second=dict(id='different-trace-label',command='a',output_check={'contains':['first']})
        plan=dict(mode='online-tvcache',tcg_max_snapshots=1,
            trajectories=[dict(steps=[first]),dict(steps=[second],arrival_ns=20000000)])
        backend,result=await self.run_mode(plan)
        self.assertEqual(result['cache_hits'],1)
        self.assertEqual(sum(c[0]=='exec' for c in backend.calls),1)
        second['output_check']={'contains':['different output']}
        backend=MockBackend();result=await RolloutEngine(backend).run(WORKLOAD,plan)
        self.assertEqual(result['status'],'FAIL')
        self.assertIn('output marker missing',result['error'])
        self.assertFalse(backend.live);self.assertFalse(backend.snaps)

    async def test_mcts_scores_and_ancestor_backtrack(self):
        scores={f'g{g}.{p}.{k}':k for g in range(1,4) for p in range(3) for k in range(2)}
        backend,result=await self.run_mode(dict(mode='mcts-beam',depth=3,beam_width=2,fanout=2,scores=scores,
                                              backtrack={'3':dict(generation=0,index=0)}))
        root=next(r[2] for r in backend.calls if r[0]=='snapshot')
        last=result['search_history'][-1]['candidates']
        self.assertEqual(sum(r['parent_snapshot']==root for r in last),2)
        self.assertEqual(Counter(r[0] for r in backend.calls),dict(create=1,exec=12,snapshot=7,fork=12,delete=13,delete_snapshot=7))

    async def test_cluster_and_failure_cleanup(self):
        groups=[dict(workload=WORKLOAD,plan=dict(mode='cold-grpo',group_size=1)) for _ in range(3)]
        backend,result=await self.run_mode(dict(mode='cluster-mix',groups=groups,max_groups=2))
        self.assertEqual(result['completed_rollouts'],3)
        self.assertEqual(Counter(r[0] for r in backend.calls),dict(create=3,exec=6,delete=3))
        backend=MockBackend();engine=RolloutEngine(backend)
        bad=dict(WORKLOAD,steps=[dict(id='fail',command='false',fail=True)])
        result=await engine.run(bad,dict(mode='cold-grpo',group_size=3))
        self.assertEqual(result['status'],'FAIL');self.assertFalse(backend.live);self.assertFalse(backend.snaps)
