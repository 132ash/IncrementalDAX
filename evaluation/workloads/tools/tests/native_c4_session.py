"""Opt-in C4 session failure and control on two fresh A guests. No provider."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT
from record_task_fixture import C4, C4_SCRIPTS
from task_inputs import admit
from evaluation.rollout.backends import UPSTREAM
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.rollout.vm.diagnostics import diagnostic_args, diagnostic_target
from evaluation.rollout.vm.transport import ShellExited

# Reconstruct the shape of the last successful small-tree check. Introduce
# a known mismatch after restoration. The original failed command is unknown.
PACK = """python3 - <<'TREE'
from pathlib import Path
root = Path('/tmp/rs_in')
for name in ['a/b/c', 'empty/e2', 'many']:
    (root / name).mkdir(parents=True)
(root / 'a/big.bin').write_bytes(bytes(20480000))
(root / 'a/b/c/deep.bin').write_bytes(b'deep!\\n')
(root / 'a/link').symlink_to('b/c/deep.bin')
(root / 'root.txt').write_bytes(b'root!\\n')
(root / 'empty.txt').touch()
for i in range(100):
    (root / f'many/f{i:03}.txt').write_bytes(bytes(i))
TREE
uv run --offline --no-sync python compress.py /tmp/rs_in /tmp/rs_out
test "$(find /tmp/rs_out -type f | wc -l)" -eq 2
df -B1 --output=avail /app | tail -1"""
CHECK = """uv run --offline --no-sync python decompress.py /tmp/rs_out
diff -r --no-dereference /tmp/rs_in /tmp/rs_out
printf changed >> /tmp/rs_out/root.txt
cmp -s /tmp/rs_in/root.txt /tmp/rs_out/root.txt
touch /tmp/unexpected"""


class Probe:
    def __init__(self, backend, policy):
        self.vm = backend

    async def exercise(self, workload, scoped):
        sid = await self.vm.create(workload)

        async def run(command, expected=0):
            result = await self.vm.exec(sid, dict(command=command, timeout=180, persistent=True))
            if result['timed_out'] or result['exit_code'] != expected:
                raise AssertionError(f"unexpected tool result {result['exit_code']}")
            return result['stdout']

        try:
            await run(C4_SCRIPTS)
            def strict(command):
                return '(set -e\n' + command + '\n)' if scoped else 'set -e\n' + command

            available = int(await run('original=$$\n' + strict(PACK)))
            if scoped:
                await run(strict(CHECK), expected=1)
                await run('test "$original" = "$$" && test ! -e /tmp/unexpected && '
                          'test "$(cat /tmp/rs_out/root.txt)" = $\'root!\\nchanged\'')
                return dict(free_bytes=available, tool_exit_code=1, same_shell=True)
            try:
                await run(CHECK)
            except ShellExited as exc:
                if not str(exc).endswith(':exit_code=1') or sid in self.vm.shell.endpoints:
                    raise
                # Read the guest filesystem independently. Never restart the
                # persistent shell or retry the command whose receipt was lost.
                await self.vm.command('exec', sid, '--', 'bash', '-c',
                                      'test ! -e /tmp/unexpected && '
                                      'test "$(cat /tmp/rs_out/root.txt)" = $\'root!\\nchanged\'')
                return dict(free_bytes=available, session_error=str(exc))
            raise AssertionError('expected persistent errexit to end the session')
        finally:
            await self.vm.delete(sid)

    async def run(self, workload, plan):
        start = time.monotonic_ns()
        lost = await self.exercise(workload, False)
        scoped = await self.exercise(workload, True)
        return dict(status='PASS', lost=lost, scoped=scoped, elapsed_ns=time.monotonic_ns() - start)


async def main():
    args = diagnostic_args(argparse.ArgumentParser(description=__doc__), backends=(UPSTREAM,))
    if args.backends != [UPSTREAM]:
        raise ValueError('this diagnostic needs upstream A')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    task = admit(ROOT / 'tasks' / C4, 'cold-grpo')
    manifest = task['manifest']
    cfg = manifest['execution']
    workload = dict(spec=dict(task_id=C4, image=manifest['image'], branch_type='cold-grpo',
                              memory_mib=manifest['resources']['memory_mib'], vcpu=manifest['resources']['vcpus']),
                    cwd=cfg['cwd'], uploads=task['uploads'], bootstrap=cfg['bootstrap'], env=cfg.get('env', {}))
    result = await load_asb_runtime().run_case(dict(backend=UPSTREAM), workload, dict(mode='diagnostic'),
                                              diagnostic_target(args, UPSTREAM), args.output, engine_factory=Probe)
    print(json.dumps({k: result.get(k) for k in ('status', 'lost', 'scoped', 'error')}))
    return int(result['status'] != 'PASS' or not result['service_cleanup']['verified'])


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
