"""An isolated writeback probe. Never run on a measured or sampled VM."""
import asyncio
import json
from pathlib import Path
import re
import shutil
import signal
import tempfile

TOOL = """
import json, os, tempfile
from pathlib import Path
with tempfile.NamedTemporaryFile(dir='/') as output:
    output.write(os.urandom(8192))
    output.flush()
    os.fsync(output.fileno())
    os.sync()
print(json.dumps(dict(write_cache=Path('/sys/block/vdb/queue/write_cache').read_text().strip())))
"""


def completed(device):
    # Linux block stat's sixteenth field is the count of completed FLUSH requests.
    return int((device/'stat').read_text().split()[15])


def successful_syncs(rows, work):
    names = set()
    for line in rows:
        match = re.search(r'\b(?:fsync|fdatasync)\(\d+<([^>]+)>\)\s+= 0$', line)
        if match:
            path = Path(match[1])
            if path.is_relative_to(work) and path.name in ('upper.data', 'upper.index'):
                names.add(path.name)
    return sorted(names)


def observed(receipt):
    """Do not trust a cached summary flag without its matching readbacks."""
    return (receipt.get('scope') == 'preparation' and receipt.get('vmm_cache') == 'Writeback' and
            receipt.get('guest_queue') == receipt.get('host_queue') == 'write back' and
            type(receipt.get('flush_delta')) is int and receipt['flush_delta'] > 0 and
            receipt.get('synced') == ['upper.data', 'upper.index'])


def confirmed(prepared, session, cache_type):
    rows = prepared.get('flush_audits', [])
    return bool(rows and cache_type == 'Writeback' and len(rows) == len(prepared['spec']['images']) and
                all(observed(r) and r['backend'] == session.profile['name'] and
                    r['build_id'] == session.target['build_id'] and r['boot_id'] == session.process_identity['boot_id']
                    for r in rows))


async def audit(backend, sid, row):
    """Require the VMM, both block queues and the storage worker to agree."""
    session = backend.session
    device = Path('/sys/block')/Path(row['device']).name
    pid = row['storage_pid']
    result = dict(scope='preparation', build_id=session.target['build_id'],
                  backend=session.profile['name'], boot_id=session.process_identity['boot_id'],
                  vmm_cache=row['vmm_cache'], host_queue=(device/'queue/write_cache').read_text().strip(),
                  durable_flush='unknown')
    if row['vmm_cache'] != 'Writeback':
        result['reason'] = 'no writeback on user_rootfs'
        return result
    if not shutil.which('strace'):
        result['reason'] = 'strace unavailable'
        return result
    work = Path('/proc', str(row['pid']), 'cwd').resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=session.output) as tmp:
        prefix = Path(tmp)/'flush'
        tracer = await asyncio.create_subprocess_exec(
            'strace', '-ff', '-qq', '-yy', '-e', 'trace=fsync,fdatasync', '-o', str(prefix),
            '-p', str(pid), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            for _ in range(100):
                if tracer.returncode is not None:
                    result['reason'] = 'storage tracing unavailable'
                    return result
                status = Path('/proc', str(pid), 'status').read_text()
                if re.search(r'^TracerPid:\s*'+str(tracer.pid)+r'$', status, re.MULTILINE):
                    break
                await asyncio.sleep(.02)
            else:
                result['reason'] = 'storage tracer not ready'
                return result
            before = completed(device)
            reply = await backend.command('exec', sid, '--', 'python3', '-c', TOOL, timeout=60)
            result['guest_queue'] = json.loads(reply['stdout'])['write_cache']
            result['flush_delta'] = completed(device)-before
        finally:
            if tracer.returncode is None:
                tracer.send_signal(signal.SIGINT)
            await tracer.communicate()
        lines = (line for file in Path(tmp).glob('flush.*') for line in file.read_text().splitlines())
        result['synced'] = successful_syncs(lines, work)
        if observed(result):
            result['durable_flush'] = True
        return result
