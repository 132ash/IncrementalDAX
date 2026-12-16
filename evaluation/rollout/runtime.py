"""Shared AgentENV operations and runtime evidence for sampling and replay."""
import asyncio
from pathlib import Path
import re
import sys
import time
import uuid

from .backends import DROP, ZERO_POLICY
from .vm.evidence import observe_service, observe_vm
from .vm.guest_drop import drop_guest
from .vm.transport import ShellTransport
from .vm.target import IMAGE_CACHE, resolve_target, service_environment, storage_layout, validate_profile

__all__ = (
    'AgentEnvRuntime', 'IMAGE_CACHE', 'load_asb_runtime', 'observe_service', 'observe_vm',
    'resolve_target', 'service_environment', 'storage_layout', 'validate_profile',
)


def load_asb_runtime():
    """Load the script-based ASB runner only when an entry point needs a VM."""
    scripts = str(Path(__file__).resolve().parents[1] / 'AgentSandboxBench/scripts')
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import evaluation_runtime
    return evaluation_runtime


class AgentEnvRuntime:
    """Native handles are scoped to one service. No shell state is reconstructed."""

    lease_seconds = 4 * 60 * 60

    def __init__(self, session):
        self.session = session
        self.cli = session.target.get('cli', str(Path(session.target['idax_root'])/'build/cargo/release/aenv'))
        self.live = {}
        self.snapshots = {}
        self.lifecycle = []
        self.max_live = 0
        self.shell = ShellTransport(session.url) if session.target.get('persistent_shell') else None
        self._dependencies = {}
        self._restoring = set()
        self._releasing = set()
        self._capturing = set()
        self._snapshot_rows = {}
        self._attempted_drops = set()
        self.ablation = session.target.get('host_cache_policy') == ZERO_POLICY
        self.guest_drop = session.target.get('backend') == DROP
        if self.guest_drop != (session.target.get('guest_cache_policy') == 'sync-drop-1'):
            raise ValueError('guest cache policy does not match backend')
        self._retiring = set()
        self.sandbox_ids = {}
        self.cli_observed = False

    async def command(self, *args, check=True, timeout=1800):
        process = await asyncio.create_subprocess_exec(
            self.cli, *map(str, args), env=self.session.env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            if args[0] == 'start' and self.shell and not self.cli_observed:
                if not Path('/proc', str(process.pid), 'exe').samefile(self.cli):
                    raise ValueError('running aenv differs from build manifest')
                self.cli_observed = True
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        result = dict(exit_code=process.returncode, stdout=stdout.decode(errors='replace'),
                      stderr=stderr.decode(errors='replace'))
        if check and process.returncode:
            raise RuntimeError('aenv ' + str(args[0]) + ' failed: ' + result['stderr'][-2000:])
        return result

    def _register(self, response, workload):
        sid = response['stdout'].strip()
        uuid.UUID(sid)
        if sid in self.live:
            raise ValueError('duplicate sandbox handle')
        self.sandbox_ids[sid] = 'vm-%06d' % (len(self.sandbox_ids)+1) if self.shell else sid
        self.live[sid] = workload
        self.max_live = max(self.max_live, len(self.live))
        return sid

    async def start(self, reference, workload):
        spec = workload['spec']
        start = time.monotonic_ns()
        result = await self.command('start', '--cold', '-d', '--timeout', str(self.lease_seconds),
                                    '--cpu', spec.get('vcpu', 2), '--memory', spec['memory_mib'], reference)
        sid = self._register(result, workload)
        self.lifecycle.append(dict(operation='start', sandbox_id=self.sandbox_ids[sid],
                                   start_request_ns=time.monotonic_ns() - start))
        return sid

    async def run_with_renewal(self, run, *args):
        """Keep owned VMs alive across long model waits. A stopped driver leaves a finite TTL."""
        task = asyncio.create_task(run(*args))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=self.lease_seconds / 2)
                if task.done():
                    break
                # A branch may retire while a renewal is in flight.
                for sid in tuple(self.live):
                    if sid not in self.live or sid in self._retiring:
                        continue
                    try:
                        await self.command('timeout', sid, str(self.lease_seconds))
                    except Exception:
                        if sid in self.live and sid not in self._retiring:
                            raise
            return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def exec(self, sid, step):
        if sid not in self.live or self.shell is None:
            raise ValueError('no owned Bash session')
        if sid in self._capturing:
            raise RuntimeError('snapshot in progress')
        return await self.shell.exec(sid, step)

    async def rollout_snapshot(self, sid, event, row):
        """Pass one replay event through the command backend's snapshot wrapper."""
        if (sid not in self.live or sid in self._snapshot_rows or event['kind'] != 'SNAPSHOT'
                or event['payload']['purpose'] != 'rollout'
                or any(row[k] != event[k] for k in ('event_id', 'group_id', 'branch_id', 'turn_id'))):
            raise ValueError('invalid rollout checkpoint owner')
        row.update(sandbox_id=self.sandbox_ids[sid], checkpoint_id=event['payload']['checkpoint_id'])
        self._snapshot_rows[sid] = row
        try:
            return await self.snapshot(sid)
        finally:
            del self._snapshot_rows[sid]

    async def snapshot(self, sid):
        if sid not in self.live:
            raise ValueError('snapshot outside owned sandbox')
        if self.shell and sid not in self.shell.endpoints:
            raise RuntimeError('cannot snapshot an indeterminate shell')
        if sid in self._capturing or (self.shell and self.shell.locks[sid].locked()):
            raise RuntimeError('cannot snapshot an active foreground operation')
        start = time.monotonic_ns()
        self._capturing.add(sid)
        row = self._snapshot_rows.get(sid)
        drop = None
        try:
            if self.guest_drop:
                if row is None or not self.shell or sid in self._retiring:
                    raise ValueError('A-drop requires an active rollout checkpoint')
                key = (row['group_id'], row['checkpoint_id'])
                if key in self._attempted_drops:
                    raise ValueError('duplicate guest cleanup attempt')
                self._attempted_drops.add(key)
                drop = await drop_guest(self, sid, row)
            create = time.monotonic_ns()
            if drop is not None:
                drop['gap_ns'] = create - drop['rpc_return_ns']
                if drop['gap_ns'] < 0:
                    raise ValueError('snapshot request precedes guest control')
            value = await self.command('snapshot', 'create', sid)
            end = time.monotonic_ns()
        finally:
            self._capturing.remove(sid)
        self.lifecycle.append(dict(operation='snapshot', commit_ns=end - start))
        match = re.search(r'^Created snapshot (\S+)', value['stdout'], re.MULTILINE)
        if not match:
            raise ValueError('snapshot ID missing from CLI response')
        snap = match[1]
        if snap in self.snapshots:
            raise ValueError('duplicate snapshot handle')
        self.snapshots[snap] = self.live[sid]
        if row is not None:
            row.update(snapshot_id=snap, create_start_ns=create, create_ns=end - create)
            if drop is not None:
                drop.update(snapshot_id=snap, status='PASS')
        if self.shell:
            self.shell.snapshot(sid, snap)
        return snap

    async def fork(self, snapshot):
        if snapshot not in self.snapshots or snapshot in self._releasing:
            raise ValueError('fork outside owned snapshot')
        restore_id = (snapshot, object())
        self._restoring.add(restore_id)
        try:
            start = time.monotonic_ns()
            value = await self.command('start', '-d', '--timeout', str(self.lease_seconds), snapshot)
            sid = self._register(value, self.snapshots[snapshot])
            self._dependencies[sid] = snapshot
            ready = time.monotonic_ns()
            if self.shell:
                try:
                    await self.shell.restore(snapshot, sid, self.live[sid])
                except BaseException:
                    await self.retire(sid)
                    raise
            self.lifecycle.append(dict(operation='fork', sandbox_id=self.sandbox_ids[sid],
                                       snapshot_id=snapshot, restore_request_ns=ready - start,
                                       reconnect_ns=time.monotonic_ns() - ready,
                                       executable_ready_ns=time.monotonic_ns() - start))
            return sid
        finally:
            self._restoring.remove(restore_id)

    async def retire(self, sid):
        if sid not in self.live:
            raise ValueError('delete outside owned sandbox')
        self._retiring.add(sid)
        try:
            await self.command('rm', sid)
        finally:
            self._retiring.discard(sid)
        del self.live[sid]
        self._dependencies.pop(sid, None)
        if self.shell:
            self.shell.retire(sid)

    async def release(self, snapshot):
        if snapshot not in self.snapshots or snapshot in self._releasing:
            raise ValueError('delete outside owned snapshot')
        if self.shell and (snapshot in self._dependencies.values() or
                           any(key == snapshot for key, _ in self._restoring)):
            raise ValueError('snapshot still has dependent restores')
        self._releasing.add(snapshot)
        try:
            await self.command('template', 'delete', snapshot)
            del self.snapshots[snapshot]
            if self.shell:
                self.shell.snapshots.pop(snapshot, None)
        finally:
            self._releasing.remove(snapshot)
