#!/usr/bin/env python3
"""Run focused IO, mapping-alias and checkpoint-lifecycle experiments."""
import argparse
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').exists())
sys.path.insert(0, str(ROOT / 'performance/scripts'))
from run import measurement_environment, owned_runtime, artifact
from prepare import prepare, evict_base_cache
from runtime import save, inactive
from session import Session, memory_snapshot
from bindings import BindingManager
from memory_checkpoint import read_memory_root


class ChainSession(Session):
    def new_pool(self):
        if self.vm and getattr(self.args, 'reclaim_pools', False):
            protected = [self.pool.layer] if hasattr(self, 'pool') else []
            released = BindingManager(self.vm.qmp).reclaim_pools(protected_layers=protected)
            self.reclaimed = getattr(self, 'reclaimed', []) + released
            # This experiment retains durable roots, not standalone memory roots.
            # Previous saves have acknowledged before the next generation starts;
            # guest/native references and active historical mappings veto unbind.
            for binding in released:
                pool = next((p for p in self.pools if p.layer == binding['layer']), None)
                if pool is not None:
                    identity = (pool.path.stat().st_dev, pool.path.stat().st_ino)
                    for path in list(self.retained):
                        if path.exists() and (path.stat().st_dev, path.stat().st_ino) == identity:
                            path.unlink()
                            self.retained.remove(path)
                    pool.close()
                    self.pools.remove(pool)
        return super().new_pool()


def cpu(pid):
    fields = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')


def command(session, operation, **kw):
    session.channel.send('COMMAND', dict(operation=operation, **kw))
    return session.channel.receive('RESULT')


def stop(session):
    session.channel.send('COMMAND', dict(operation='stop'))
    session.channel.receive('DRAINED')
    session.vm.wait('CMP_GUEST_PASS')
    session.vm.process.wait(timeout=30)
    log = session.vm.log.read_text()
    import re
    if re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular', log):
        raise RuntimeError('guest reported a kernel diagnostic')


def verify_chain(session, pattern, generations, output):
    rows, expected = [], bytearray(64 * 4096)
    for step in range(generations):
        generation = step + 2
        page = step if pattern == 'append' else 0
        expected[page*4096:(page+1)*4096] = generation.to_bytes(8, 'little') * 512
        raw, content = session.work / 'verify.ext4', session.work / 'history.readback'
        try:
            subprocess.run([str(session.args.binaries / 'idax-read-view'), str(session.catalog),
                f'memory-{generation}', str(raw)], check=True, capture_output=True)
            check = subprocess.run(['e2fsck', '-fn', str(raw)], check=True, capture_output=True, text=True)
            subprocess.run(['debugfs', '-R', f'dump /history {content}', str(raw)], check=True, capture_output=True)
            if content.read_bytes() != expected:
                raise RuntimeError(f'independent durable root differs at generation {generation}')
            rows.append(dict(generation=generation, bytes=len(expected), result='PASS', e2fsck=check.stdout + check.stderr))
            save(output / 'verification.json', rows)
        finally:
            raw.unlink(missing_ok=True)
            content.unlink(missing_ok=True)
    return rows


def run_one(work, output, inputs, system, args, *, pattern='repeat', window=0):
    output.mkdir(parents=True)
    session = ChainSession(work, inputs, system, 0, args)
    result = dict(system=system, kind=args.kind, pattern=pattern, history_window=window, result='RUNNING')
    try:
        result['startup'] = session.start()
        if args.kind == 'aliases':
            result['aliases'] = command(session, 'aliases')
            result['checkpoints'] = []
            for generation in (2, 3):
                if generation > 2:
                    session.prepare_next()
                session.channel.send('COMMAND', dict(operation='checkpoint', generation=generation))
                result['checkpoints'].append(session.checkpoint(generation))
                session.verify_live()
        elif args.kind == 'io':
            result['initial_private_fill'] = command(session, 'io-init')
            result['cases'] = []
            cases = [('read', 4096, 10000, 1, 0, 0), ('read', 4096, 10000, 4, 0, 1),
                ('write', 4096, 10000, 1, 16, 1), ('write', 65536, 1024, 4, 64, 0),
                ('write', 262144, 256, 4, 16, 1), ('write', 1048576, 256, 1, 8, 0),
                ('write', 4194304, 64, 1, 2, 0)]
            for case in cases:
                before = session.backend.call('metrics') if system == 'idax' else None
                transport_before = session.backend.call('ublk_metrics') if system == 'idax' and not args.original else None
                from metrics import daemon_pid
                backend_pid = session.backend.pid if system == 'idax' else daemon_pid(session.backend.process.pid, 'uvm-ublk-daemon')
                before_cpu = cpu(backend_pid)
                row = command(session, 'io', arguments=case)
                row.update(arguments=case, backend_before=before,
                    transport_before=transport_before,
                    transport_after=session.backend.call('ublk_metrics') if system == 'idax' and not args.original else None,
                    backend_after=session.backend.call('metrics') if system == 'idax' else None,
                    backend_cpu_seconds=cpu(backend_pid)-before_cpu)
                result['cases'].append(row)
                save(output / 'summary.json', result)
        else:
            result['checkpoints'], result['memory'] = [], []
            for step in range(args.generations):
                generation = step + 2
                if step:
                    session.prepare_next()
                command(session, 'write', generation=generation, page=step if pattern == 'append' else 0)
                session.channel.send('COMMAND', dict(operation='checkpoint', generation=generation))
                row = session.checkpoint(generation)
                session.verify_live()
                if window:
                    command(session, 'hold', table=read_memory_root(session.controller.runtime_base), window=window)
                row['bindings'] = session.vm.qmp.execute('x-query-idax')
                row['reclaimed_bindings'] = len(getattr(session, 'reclaimed', []))
                save(output/f'checkpoint-{generation}.json',row)
                result['checkpoints'].append(dict(generation=generation))
                if step in (0, 1, 15, 31, 47, 63) or (args.observe_all_generations and step >= 48):
                    memory_snapshot([session], output / f'memory-{generation}.json')
                    result['memory'].append(dict(generation=generation))
                save(output / 'summary.json', result)
        result['final_memory'] = memory_snapshot([session], output / 'memory-final.json')
        if args.kind == 'io' and args.checkpoint_io:
            session.channel.send('COMMAND', dict(operation='checkpoint', generation=2))
            result['io_checkpoint'] = session.checkpoint(2)
            session.verify_live()
            result['post_checkpoint_memory'] = memory_snapshot([session], output/'memory-after-checkpoint.json')
        stop(session)
    finally:
        cleanup = session.close()
        if cleanup['result'] != 'PASS':
            raise RuntimeError(cleanup)
    if args.kind == 'chain':
        # Retain full observation history only after the final measurement.
        result['checkpoints']=[json.loads((output/f'checkpoint-{r["generation"]}.json').read_text())
            for r in result['checkpoints']]
        result['memory']=[dict(r,**json.loads((output/f'memory-{r["generation"]}.json').read_text()))
            for r in result['memory']]
        # Start a new VM using only the durable root, after the producer and
        # every tmpfs pool have exited. The byte oracle is independent of PFNs.
        consumer_inputs = work / 'restore-inputs'
        (consumer_inputs / 'normalized').mkdir(parents=True)
        shutil.copy2(inputs / 'workload.json', consumer_inputs / 'workload.json')
        base = f'memory-{args.generations + 1}'
        subprocess.run([str(args.binaries/'idax-read-view'), str(session.catalog), base,
            str(consumer_inputs/'normalized/manifest.json'), '--compact-manifest'], check=True)
        words = [0] * 64
        for step in range(args.generations):
            words[step if pattern == 'append' else 0] = step + 2
        consumer_args = argparse.Namespace(**vars(args))
        consumer_args.base_name, consumer_args.restore_words = base, words
        consumer_args.aperture_bytes = 4 << 30
        # Keep the absolute UNIX control socket below sockaddr_un's 108 bytes.
        consumer = Session(work/'c', consumer_inputs, 'idax', 0, consumer_args)
        try:
            result['new_consumer'] = consumer.start()
            stop(consumer)
        finally:
            cleanup = consumer.close()
            if cleanup['result'] != 'PASS':
                raise RuntimeError(cleanup)
        result['verification'] = verify_chain(session, pattern, args.generations, output)
    if args.kind == 'io' and args.checkpoint_io:
        # Check the durable copy after every producer, pool and backend exits.
        raw, content = work/'verify.ext4', work/'io.readback'
        try:
            if system == 'idax':
                subprocess.run([str(args.binaries/'idax-read-view'),str(session.catalog),
                    'memory-2',str(raw)],check=True,capture_output=True)
            else:
                layers=json.loads((work/'snapshot-2.json').read_text())['lowers']
                subprocess.run([str(args.binaries/'comparison-overlaybd-fixture'),'unpack',
                    str(raw),*layers],check=True,capture_output=True)
            checked=subprocess.run(['e2fsck','-fn',str(raw)],check=True,capture_output=True,text=True)
            subprocess.run(['debugfs','-R',f'dump /io-probe {content}',str(raw)],check=True,capture_output=True)
            assert content.stat().st_size == 256 << 20
            with content.open('rb') as stream:
                expected=b'Q'*(1 << 20)
                for _ in range(256):
                    assert stream.read(1 << 20) == expected
            result['durable_io_verification']=dict(result='PASS',bytes=256 << 20,
                e2fsck=checked.stdout+checked.stderr)
        finally:
            raw.unlink(missing_ok=True)
            content.unlink(missing_ok=True)
    if args.kind == 'aliases':
        result['verification'] = []
        for generation in (2, 3):
            raw, content = work / 'verify.ext4', work / 'aliases.readback'
            subprocess.run([str(args.binaries/'idax-read-view'),str(session.catalog),f'memory-{generation}',str(raw)],check=True,capture_output=True)
            check = subprocess.run(['e2fsck','-fn',str(raw)],check=True,capture_output=True,text=True)
            subprocess.run(['debugfs','-R',f'dump /aliases {content}',str(raw)],check=True,capture_output=True)
            assert content.read_bytes() == bytes.fromhex(result['aliases']['expected_hex'])
            result['verification'].append(dict(generation=generation,result='PASS',e2fsck=check.stdout+check.stderr))
            raw.unlink(); content.unlink()
    result['result'] = 'PASS'
    save(output / 'summary.json', result)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kind', choices=('io', 'chain', 'aliases'), required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--rounds', type=int, default=3)
    p.add_argument('--generations', type=int, choices=(2, 16, 64), default=16)
    p.add_argument('--patterns', nargs='+', choices=('repeat', 'append'), default=['repeat', 'append'])
    p.add_argument('--windows', nargs='+', type=int, choices=(0, 2), default=[0])
    p.add_argument('--buffers', nargs='+', choices=('4', '8', '16', '128', 'overlaybd'), default=['4', 'overlaybd'])
    p.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    p.add_argument('--observe-all-generations', action='store_true')
    p.add_argument('--checkpoint-io', action='store_true')
    p.add_argument('--original', action='store_true', help='frozen producer/kernel; IO pressure only, 128 MiB')
    p.add_argument('--kernel-append', default=None)
    args = p.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    args.binaries = ROOT / 'target/release'
    args.kernel = ROOT / f'build/kernel-{args.profile}/arch/x86/boot/bzImage'
    if args.original:
        if args.kind != 'io' or args.buffers != ['128']:
            p.error('--original requires --kind io --buffers 128')
        args.binaries = ROOT/'build/memory-footprint-baseline'
        args.kernel = args.binaries/'bzImage'
        args.kernel_append = ''
    args.baseline = ROOT / 'build/agentenv-durable-target/release/uvm-ublk-daemon'
    args.guest_script = str(Path(__file__).with_name('focused_guest.py').relative_to(ROOT))
    args.aperture_bytes = (128 if args.kind == 'chain' else 4) << 30
    if args.kernel_append is None:
        args.kernel_append = f'idax.lazy_memmap={int(args.kind == "chain")}'
    args.reclaim_pools = args.kind == 'chain'
    args.observe_guest_memory = True
    save(args.output / 'plan.json', {k: str(v) if isinstance(v, Path) else v for k,v in vars(args).items()})
    save(args.output/'builds.json',[artifact(path) for path in [args.kernel,
        args.binaries/'idax-overlaybd',args.binaries/'idax-read-view',args.baseline,
        ROOT/'build/qemu/qemu-system-x86_64',ROOT/'build/memory-io-probe']])
    os.environ.update(IDAX_BLOCK_TRANSPORT='ublk', IDAX_HOST_WRITEBACK='shared')
    original_affinity = os.sched_getaffinity(0)
    rows = []
    try:
        os.sched_setaffinity(0, {34, 36, 38, 40, 42})
        with ExitStack() as stack:
            lock = stack.enter_context((ROOT / 'build/index-mmap-measure.lock').open('a+'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stack.enter_context(measurement_environment(args.output))
            with owned_runtime(args.output) as work:
                inputs = work / 'inputs'
                if args.kind == 'aliases':
                    inputs.mkdir()
                    tree = inputs/'tree'; tree.mkdir()
                    (tree/'aliases').write_bytes(b'A'*(8*4096))
                    raw = inputs/'base.ext4'
                    with raw.open('wb') as stream: stream.truncate(1 << 30)
                    subprocess.run(['mkfs.ext4','-q','-F','-b','4096','-N','65536','-J','size=32','-d',str(tree),str(raw)],check=True)
                    fd = os.open(raw,os.O_RDWR)
                    try:
                        for page in range(8):
                            block = int(subprocess.check_output(['debugfs','-R',f'bmap /aliases {page}',str(raw)],stderr=subprocess.DEVNULL))
                            assert block > 0
                            os.pwrite(fd, (b'B' if page==3 else b'C' if page==4 else b'\0')*4096,block*4096)
                        os.fsync(fd)
                    finally: os.close(fd)
                    subprocess.run([str(args.binaries/'idax-filesystem-fixture'),str(raw),str(inputs/'normalized')],check=True)
                    save(inputs/'workload.json',dict(filesystem_bytes=1<<30,source='aliases'))
                    save(inputs/'preparation.json',dict(byte_recipe='zero zero zero B C zero zero zero',filesystem_bytes=1<<30))
                else:
                    prepare('prettier', ROOT / 'build/prettier-6604/testbed', inputs, args.binaries, 1 << 30)
                shutil.copy2(inputs / 'workload.json', args.output / 'workload.json')
                shutil.copy2(inputs / 'preparation.json', args.output / 'preparation.json')
                for repeat in range(1, args.rounds + 1):
                    configurations = (list(args.buffers) if args.kind == 'io' else
                        [('repeat',0)] if args.kind == 'aliases' else [(p,w) for p in args.patterns for w in args.windows])
                    if repeat % 2 == 0:
                        configurations.reverse()
                    for configuration in configurations:
                        if args.kind == 'io':
                            budget = configuration
                            depth, size = {'4':(16,262144),'8':(32,262144),'16':(16,1048576),'128':(128,1048576),'overlaybd':(16,262144)}[budget]
                            system, pattern, window = ('overlaybd' if budget == 'overlaybd' else 'idax'), 'repeat', 0
                            label = f'io-{budget}-{repeat}'
                        else:
                            pattern, window = configuration
                            depth, size, system = 16, 262144, 'idax'
                            label = f'chain-{pattern}-window{window}-{repeat}'
                        os.environ.update(IDAX_UBLK_DEPTH=str(depth), IDAX_UBLK_BUFFER_BYTES=str(size))
                        if args.original:
                            os.environ.pop('IDAX_UBLK_DEPTH', None)
                            os.environ.pop('IDAX_UBLK_BUFFER_BYTES', None)
                        save(args.output / f'cache-{label}.json', evict_base_cache(inputs))
                        output, run = args.output / label, work / 'sample'
                        print('START', label, flush=True)
                        try:
                            request=work/'sample-request.json'
                            save(request,dict(work=str(run),output=str(output),inputs=str(inputs),
                                system=system,pattern=pattern,window=window,
                                args={k:str(v) if isinstance(v,Path) else v for k,v in vars(args).items()}))
                            subprocess.run([sys.executable,__file__,'--sample-request',str(request)],check=True)
                            row=json.loads((output/'summary.json').read_text())
                            rows.append(dict(label=label, **row))
                        finally:
                            if run.exists():
                                output.mkdir(exist_ok=True)
                                inactive([run])
                                subprocess.run(['sudo','-n','chown','-R',f'{os.getuid()}:{os.getgid()}',str(run)],check=True)
                                shutil.rmtree(run)
                        save(args.output / 'summary.json', dict(status='RUNNING', samples=rows))
                        print('PASS', label, flush=True)
        save(args.output / 'summary.json', dict(status='PASS', samples=rows))
    except BaseException as error:
        save(args.output / 'summary.json', dict(status='FAIL', error=str(error), samples=rows))
        raise
    finally:
        os.sched_setaffinity(0, original_affinity)


if __name__ == '__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--sample-request':
        request=json.loads(Path(sys.argv[2]).read_text())
        values=request['args']
        for name in ('output','binaries','kernel','baseline'):
            values[name]=Path(values[name])
        run_one(Path(request['work']),Path(request['output']),Path(request['inputs']),
            request['system'],argparse.Namespace(**values),pattern=request['pattern'],window=request['window'])
    else:
        main()
