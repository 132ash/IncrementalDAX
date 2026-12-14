"""Async MicroVM rollout controller with owned lifecycle and bounded TCG snapshots."""
import asyncio
from collections import OrderedDict
import hashlib
import inspect
import json
import math
import time

from think_time import ThinkTimeInjector, TimeLedger

MODES=('cold-grpo','setup-prefix-grpo','bpo-tree','online-tvcache','mcts-beam','cluster-mix')


def step_key(step):
    oracle_fields={'id','expected_exit_code','stdout_sha256','validator','output_check','llm_response_ns'}
    request={k:v for k,v in step.items() if k not in oracle_fields}
    return hashlib.sha256(json.dumps(request,sort_keys=True,separators=(',',':')).encode()).hexdigest()


class RolloutEngine:
    def __init__(self, backend, *, think_time='none', retire_on_finish=True,
                 monitor=None, sleep=asyncio.sleep, clock=time.monotonic_ns):
        self.backend=backend;self.think=ThinkTimeInjector(think_time)
        self.retire_on_finish=retire_on_finish;self.monitor=monitor
        self.sleep,self.clock=sleep,clock;self.ledger=TimeLedger()
        self.live={};self.snapshots={};self.results=[];self.cache_hits=0
        self.peak_live=0;self.cleanup_errors=[];self.sequence=0
        self.monitor_lock=asyncio.Lock()

    async def call(self, operation, *args, **kwargs):
        started=self.clock();error=None;value=None
        try:
            value=await getattr(self.backend,operation)(*args,**kwargs)
            return value
        except BaseException as exc:
            error=repr(exc);raise
        finally:
            elapsed=self.clock()-started
            duration=int(value.get('tool_wall_ns',elapsed)) if operation=='exec' and isinstance(value,dict) else elapsed
            self.ledger.add('tool_wall_ns' if operation=='exec' else 'lifecycle_ns',duration,
                operation=operation,start_ns=started,end_ns=self.clock(),error=error,
                host_call_ns=elapsed,resource=str(args[0]) if args and operation!='create' else None)

    async def create(self, workload):
        sid=await self.call('create',workload)
        self.live[sid]=workload;self.peak_live=max(self.peak_live,len(self.live));return sid

    async def snapshot(self, sid):
        snap=await self.call('snapshot',sid)
        self.snapshots[snap]=self.live[sid];return snap

    async def fork(self, snap):
        if snap not in self.snapshots:raise ValueError('snapshot is not owned')
        sid=await self.call('fork',snap)
        self.live[sid]=self.snapshots[snap];self.peak_live=max(self.peak_live,len(self.live));return sid

    async def delete(self, sid):
        if sid not in self.live:raise ValueError('sandbox is not owned')
        await self.call('delete',sid);del self.live[sid]

    async def delete_snapshot(self, snap):
        if snap not in self.snapshots:raise ValueError('snapshot is not owned')
        await self.call('delete_snapshot',snap);del self.snapshots[snap]

    async def milestone(self, label):
        if self.monitor is None:return
        async with self.monitor_lock:
            result=self.monitor.milestone(label)
            if inspect.isawaitable(result):result=await result
            if result:self.ledger.add('monitor_pause_ns',result['monitor_pause_ns'],label=label)

    async def step(self, sid, step, lane, index, *, think=True, replay=False):
        value=await self.call('exec',sid,step)
        self.results.append(dict(lane=lane,index=index,step=step.get('id'),result=value,replay_for_restore=replay))
        self.validate_tool(step,value)
        if think:await self.wait_step(lane,index,step)
        return value

    @staticmethod
    def validate_tool(step,value):
        code=value.get('exit_code')
        if code!=step.get('expected_exit_code',0):
            raise RuntimeError(f"tool exit mismatch at {step.get('id')}: {code}")
        if step.get('stdout_sha256') and hashlib.sha256(value.get('stdout','').encode()).hexdigest()!=step['stdout_sha256']:
            raise RuntimeError('tool stdout digest mismatch')
        if step.get('validator'):
            from workload_registry import validate_result
            report=validate_result({'validator':step['validator']},value.get('validation',{}))
            if report['status']!='PASS':raise RuntimeError('validator failed: '+str(report['errors']))
        if step.get('output_check'):
            from workload_registry import validate_step_output
            validate_step_output(step['output_check'],value)

    async def wait_step(self,lane,index,step):
        started=self.clock()
        requested=await self.think.wait(f'{lane}/{index}',recorded_ns=step.get('llm_response_ns'),sleep=self.sleep)
        self.ledger.add('think_time_ns',self.clock()-started,requested_ns=requested,lane=lane,index=index)

    async def execute(self,sid,steps,lane,offset=0):
        for index,step in enumerate(steps,offset):await self.step(sid,step,lane,index)

    async def retire(self,sid):
        if self.retire_on_finish:await self.delete(sid)

    async def parallel(self, coroutines):
        tasks=[asyncio.create_task(c) for c in coroutines]
        try:return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            raise

    async def grpo(self,workload,plan,setup):
        count=plan.get('group_size',8)
        if type(count) is not int or count<1:raise ValueError('group_size must be positive')
        steps=workload['steps'];split=workload['setup_checkpoint_step'] if setup else 0
        if setup and not 0<split<len(steps):raise ValueError('setup checkpoint must precede a nonempty suffix')
        if setup:
            parent=await self.create(workload);await self.execute(parent,steps[:split],'setup')
            snap=await self.snapshot(parent);await self.milestone('after_setup_ckpt')
            children=await self.parallel(self.fork(snap) for _ in range(count))
            await self.delete(parent)
        else:children=await self.parallel(self.create(workload) for _ in range(count))
        await self.milestone('after_fork_ready')
        variants=plan.get('variants',[])
        terminal_group=(not setup and self.retire_on_finish and self.monitor is not None
                        and getattr(self.monitor,'profile','calibrated')!='light')
        self.terminal_sample_policy='completed_cold_group_before_retire' if terminal_group else 'finish_order'
        remaining=set(children)
        retire_lock=asyncio.Lock()
        async def run(i,sid):
            paths=plan.get('branch_steps')
            if setup and paths and any([step_key(s) for s in p[:split]]!=[step_key(s) for s in steps[:split]] for p in paths):
                raise ValueError('setup-prefix branches differ before the shared checkpoint')
            suffix=(paths[i%len(paths)] if paths else steps)[split:]
            if variants:
                variant=variants[i%len(variants)]
                suffix=[dict(step,env=dict(step.get('env',{}),**variant)) for step in suffix]
            await self.execute(sid,suffix,f'branch-{i}',split)
            if terminal_group:return
            # Other modes retain finish-order retirement; sample the last live VM.
            async with retire_lock:
                remaining.remove(sid)
                if self.retire_on_finish and not remaining:
                    await self.milestone('before_final_retire')
                await self.retire(sid)
        await self.parallel(run(i,sid) for i,sid in enumerate(children))
        if terminal_group:
            await self.milestone('before_final_retire')
            await self.parallel(self.retire(sid) for sid in children)
        return count

    @staticmethod
    def validate_tree(nodes):
        by_id={n['id']:n for n in nodes}
        if len(by_id)!=len(nodes) or not nodes:raise ValueError('empty/duplicate DAG nodes')
        visiting=set();done=set()
        def visit(name):
            if name in visiting:raise ValueError('cyclic rollout DAG')
            if name not in by_id:raise ValueError('unknown DAG dependency: '+name)
            if name in done:return
            visiting.add(name);node=by_id[name]
            for parent in ([node['parent']] if node.get('parent') else [])+node.get('after',[]):visit(parent)
            visiting.remove(name);done.add(name)
        for name in by_id:visit(name)
        return by_id

    async def tree(self,workload,plan):
        nodes=self.validate_tree(plan['nodes']);futures={k:asyncio.get_running_loop().create_future() for k in nodes}
        parents={n.get('parent') for n in nodes.values()}
        async def run(name,node):
            try:
                for dep in node.get('after',[]):await futures[dep]
                sid=await self.fork(await futures[node['parent']]) if node.get('parent') else await self.create(workload)
                if node.get('parent'):await self.milestone('after_fork_ready')
                await self.execute(sid,node['steps'],name)
                snap=await self.snapshot(sid) if name in parents else None
                if snap:await self.milestone('after_setup_ckpt')
                futures[name].set_result(snap)
                await self.retire(sid)
            except BaseException:
                if not futures[name].done():futures[name].cancel()
                raise
        await self.parallel(run(k,n) for k,n in nodes.items())
        return sum(k not in parents for k in nodes)

    async def tvcache(self,workload,plan):
        limit=plan.get('tcg_max_snapshots',8)
        if type(limit) is not int or limit<1:raise ValueError('TCG snapshot limit must be positive')
        cache=OrderedDict();outputs={};locks={};pool_lock=asyncio.Lock();began=self.clock()
        async def publish(key,snap):
            async with pool_lock:
                cache[key]=snap;cache.move_to_end(key)
                while len(cache)>limit:
                    _,evicted=cache.popitem(last=False)
                    await self.delete_snapshot(evicted)
        async def materialize(keys,index):
            async with pool_lock:
                for depth in range(index,0,-1):
                    prefix=tuple(keys[:depth])
                    if prefix in cache:
                        snap=cache[prefix];cache.move_to_end(prefix)
                        return await self.fork(snap),depth
            return await self.create(workload),0
        async def trajectory(n,row):
            arrival=row.get('arrival_ns',0)
            if type(arrival) is not int or arrival<0:raise ValueError('arrival_ns must be nonnegative')
            delay=max(0,began+arrival-self.clock())
            if delay:await self.sleep(delay/1e9)
            steps=row['steps'];keys=[step_key(s) for s in steps];sid=None;depth=0
            for i,step in enumerate(steps):
                key=tuple(keys[:i+1]);lock=locks.setdefault(key,asyncio.Lock())
                async with lock:
                    if key in outputs:
                        self.cache_hits+=1
                        self.results.append(dict(lane=f'trajectory-{n}',index=i,cache_hit=True,result=outputs[key]))
                        self.validate_tool(step,outputs[key])
                        async with pool_lock:
                            if key in cache:cache.move_to_end(key)
                    else:
                        if sid is None or depth!=i:
                            if sid is not None:await self.delete(sid)
                            sid,depth=await materialize(keys,i)
                            for replay_index in range(depth,i):
                                await self.step(sid,steps[replay_index],f'restore-{n}',replay_index,think=False,replay=True)
                        value=await self.step(sid,step,f'trajectory-{n}',i,think=False)
                        depth=i+1;snap=await self.snapshot(sid)
                        await publish(key,snap)
                        outputs[key]=value
                        await self.milestone('after_setup_ckpt')
                await self.wait_step(f'trajectory-{n}',i,step)
            if sid is not None:await self.retire(sid)
        await self.parallel(trajectory(n,row) for n,row in enumerate(plan['trajectories']))
        return len(plan['trajectories'])

    async def mcts(self,workload,plan):
        depth=plan.get('depth',6);beam=plan.get('beam_width',2);fanout=plan.get('fanout',2)
        if not 1<=depth<=12 or not 1<=beam<=4 or not 1<=fanout:raise ValueError('invalid MCTS dimensions')
        parent=await self.create(workload)
        await self.execute(parent,plan.get('prefix',[]),'mcts-prefix')
        current=[await self.snapshot(parent)];await self.delete(parent);history={0:list(current)}
        self.search_history=[];scores=plan['scores']
        for generation in range(1,depth+1):
            parents=list(current);back=plan.get('backtrack',{}).get(str(generation))
            if back:
                if back['generation']>=generation:raise ValueError('backtrack must reference an older generation')
                parents.append(history[back['generation']][back.get('index',0)])
            steps=plan.get('generation_steps',{}).get(str(generation),[workload['steps'][(generation-1)%len(workload['steps'])]])
            async def expand(p,snapshot,k):
                name=f'g{generation}.{p}.{k}'
                if name not in scores:raise ValueError('missing deterministic score: '+name)
                if not math.isfinite(float(scores[name])):raise ValueError('nonfinite MCTS score')
                sid=await self.fork(snapshot);await self.execute(sid,steps,name)
                return dict(id=name,sid=sid,parent_snapshot=snapshot,score=float(scores[name]))
            candidates=await self.parallel(expand(p,s,k) for p,s in enumerate(parents) for k in range(fanout))
            candidates.sort(key=lambda r:(-r['score'],r['id']))
            for row in candidates[beam:]:await self.delete(row['sid'])
            current=[]
            for row in candidates[:beam]:
                row['snapshot']=await self.snapshot(row['sid']);current.append(row['snapshot'])
            history[generation]=list(current)
            self.search_history.append(dict(generation=generation,candidates=candidates,backtrack=back))
            await self.milestone('after_generation_'+str(generation))
            for row in candidates[:beam]:await self.delete(row['sid'])
        return len(current)

    async def cluster(self,workload,plan):
        limit=plan.get('max_groups',4)
        if type(limit) is not int or limit<1:raise ValueError('max_groups must be positive')
        semaphore=asyncio.Semaphore(limit);began=self.clock();self.groups=[]
        async def run(index,group):
            delay=max(0,began+group.get('arrival_ns',0)-self.clock())
            if delay:await self.sleep(delay/1e9)
            async with semaphore:
                engine=RolloutEngine(self.backend,think_time=self.think.policy,retire_on_finish=self.retire_on_finish,
                                     monitor=self.monitor,sleep=self.sleep,clock=self.clock)
                result=await engine.run(group['workload'],group['plan'])
                self.groups.append(dict(index=index,result=result))
                self.results.extend(dict(t,lane=f'group-{index}/'+t['lane']) for t in result['tools'])
                self.ledger.events.extend(engine.ledger.events)
                for field in ('tool_wall_ns','think_time_ns','lifecycle_ns','monitor_pause_ns'):
                    setattr(self.ledger,field,getattr(self.ledger,field)+getattr(engine.ledger,field))
                if result['status']!='PASS':raise RuntimeError('cluster group failed')
                return result['completed_rollouts']
        return sum(await self.parallel(run(i,g) for i,g in enumerate(plan['groups'])))

    async def run(self,workload,plan):
        mode=plan['mode']
        if mode not in MODES:raise ValueError('unknown rollout mode')
        started=self.clock();failure=None;completed=0
        try:
            if mode in ('cold-grpo','setup-prefix-grpo'):completed=await self.grpo(workload,plan,mode=='setup-prefix-grpo')
            elif mode=='bpo-tree':completed=await self.tree(workload,plan)
            elif mode=='online-tvcache':completed=await self.tvcache(workload,plan)
            elif mode=='mcts-beam':completed=await self.mcts(workload,plan)
            else:completed=await self.cluster(workload,plan)
            if hasattr(self,'before_cleanup'):await self.before_cleanup()
            await self.milestone('all_done')
        except Exception as exc:failure=repr(exc)
        finally:
            for sid in list(self.live):
                try:await self.delete(sid)
                except Exception as exc:self.cleanup_errors.append(dict(resource=sid,error=repr(exc)))
            for snap in reversed(list(self.snapshots)):
                try:await self.delete_snapshot(snap)
                except Exception as exc:self.cleanup_errors.append(dict(resource=snap,error=repr(exc)))
        return dict(status='FAIL' if failure or self.cleanup_errors else 'PASS',mode=mode,error=failure,
                    completed_rollouts=completed,elapsed_ns=self.clock()-started,think_time=self.think.policy,
                    timing=self.ledger.summary(),events=self.ledger.events,tools=self.results,cache_hits=self.cache_hits,
                    peak_live=self.peak_live,cleanup=dict(sandboxes=list(self.live),snapshots=list(self.snapshots),errors=self.cleanup_errors),
                    terminal_sample_policy=getattr(self,'terminal_sample_policy','finish_order'),
                    search_history=getattr(self,'search_history',[]),groups=getattr(self,'groups',[]))
