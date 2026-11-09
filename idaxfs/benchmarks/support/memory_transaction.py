"""Memory completion arm of the common transaction workload."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import time

from common import Profile, a9, report, ROOT
from control_channel import host_channel
from overlaybd import OverlayService
from pool import Pool
from runtime_table import RuntimeTable
from memory_checkpoint import MemoryCheckpoint, read_memory_root
from memory_members import MemberIndex, ranges, decode
from metrics import ProcessMonitor
from image import create_branch


def run_one(parent, manifest, args, system):
    assert system == 'a14'
    work = parent / system
    work.mkdir()
    a9.save(work / 'config.json', {k:str(v) if isinstance(v, Path) else v for k,v in vars(args).items()} | dict(system=system))
    vm = service = channel = monitor = None
    waiter = ThreadPoolExecutor(max_workers=1, thread_name_prefix='memory-ack')
    pools, retained, rows = [], [], []
    try:
        image_start = time.perf_counter_ns()
        subprocess.run([str(ROOT / 'target/release/idax-filesystem-fixture'), str(parent / 'initial.ext4'),
                        str(work / 'normalized')], check=True)
        manifest = json.loads((work / 'normalized/manifest.json').read_text())
        image_prepare_ms = (time.perf_counter_ns() - image_start) / 1e6
        instance_start = time.perf_counter_ns()
        branch = create_branch(manifest['catalog'], work / 'catalog', args.control_bin)
        manifest['catalog'] = branch['catalog']
        service = OverlayService(args.service_bin, work / 'overlay', manifest['length'])
        vm = a9.VM(work, 'basic', a9.initrd(work, 'CMP', 'benchmarks/guest/guest_init.sh'), suite='CMP',
            drives=[service.drive], drive_cache='none', kernel_path=args.kernel,
            extra_args=['-machine','mem-merge=off','-device','virtio-serial-pci','-chardev',
                f'socket,id=bench,path={work / "control.sock"},server=on,wait=off',
                '-device','virtserialport,chardev=bench,name=idax-bench'])
        channel = vm.control_channel = host_channel(work)
        table = vm.manager.publish(manifest)
        a9.save(work / 'table1.json', table)
        runtime = RuntimeTable(table)
        pool = Pool(manifest['length'], preserve_ept=True)
        pools.append(pool)
        binding = pool.bind(vm.qmp, writable=True)
        a9.save(work / 'pool1.json', binding)
        next_pool = Pool(manifest['length'], preserve_ept=True)
        pools.append(next_pool)
        next_binding = next_pool.bind(vm.qmp, writable=True)
        ctl = MemoryCheckpoint(work / 'checkpoint', service, manifest['catalog'], args.control_bin)
        preparation_started_ns = time.time_ns()
        initial_preparation = ctl.prepare('view1')
        initial_preparation.update(image_prepare_ms=image_prepare_ms, branch=branch,
            instance_start_ms=(time.perf_counter_ns()-instance_start)/1e6)
        a9.save(work / 'publication-preparation.json', initial_preparation)
        members = None
        revision = 0
        resumes = {}
        def event(name, value):
            nonlocal revision
            if name == 'CMP_RESUMED':
                resumes[value['generation']] = dict(value, host_received_ns=time.time_ns())
                return True
            if name == 'CMP_WRITE_BOUNDARY':
                from write_diagnostics import host_boundary
                host_boundary(vm, channel, value, service.pid, pool, binding)
                return True
            if name != 'CMP_MEMORY_STAGE': return False
            revision += 1
            added = members.apply(value)
            frame = members.stage_frame(binding, added, revision)
            channel.send(f'memory-stage-{value["generation"]}.json', frame)
            return True
        channel.on_event = event
        monitor = ProcessMonitor(dict(qemu=vm.process.pid, controller=os.getpid(), backend=service.pid),
                                 retain_last=getattr(args, 'resource_detail', False))
        def wait_ack(request_id):
            value = ctl.wait_durable(request_id)
            value['caller_received_ns'] = time.time_ns()
            return value
        vm.qmp.execute('cont')
        base = 'view1'
        memory_base = work / 'table1.json'
        layers = [work / 'normalized/base/upper.data']
        for generation in range(2, args.rounds+2):
            members = MemberIndex(generation, pool.length)
            revision = 0
            prep = report(vm, 'CMP_PREPARED')
            host_start = time.time_ns()
            profile = Profile()
            revision += 1
            added = profile.time('memory_tail', members.apply, prep['memory_description'])
            frame = profile.time('memory_index', members.stage_frame, binding, added, revision)
            channel.send(f'reserved-{generation}.json', frame)
            assert report(vm, 'CMP_DETACHED') == generation
            profile.time('seal_pool', pool.seal, vm.qmp, binding)
            complete = profile.time('memory_ranges', ranges, members.members)
            dirty = ranges(decode(prep['memory_description']['dirty'], pool.length))
            delta = dict(generation=generation,length=pool.length,delta=True,compact_extents=True,
                         extents=[[start, binding['offset'] + start, size, binding['index'], binding['generation']]
                                  for start, size in complete])
            exported = dict(base=str(memory_base), delta=delta)
            ack = profile.time('memory_publish', ctl.publish, generation, base, pool, binding,
                complete, dirty, exported, compact=True, membership_revision=members.revision)
            service_before_resume = service.call('metrics')
            task = json.loads((ctl.directory / f'memory-{generation}.json').read_text())
            retained.append(Path(task['pool']))
            channel.send(f'install-{generation}.json', dict(pages=prep['count'], revision=revision,
                sealed_layer=binding['layer'], next_pool=next_binding))
            confirmation = waiter.submit(wait_ack, ack['request_id'])
            row = report(vm, 'CMP_FINISHED')
            row['service_before_resume'] = service_before_resume
            row['service_after_resume'] = service.call('metrics')
            row['resume_event'] = resumes[generation]
            wait_started = time.perf_counter_ns()
            durable = confirmation.result()
            row['trajectory_wall_ms'] += (time.perf_counter_ns()-wait_started)/1e6
            runtime.apply(delta)
            memory_base = ctl.directory / f'root-{generation}.json'
            assert read_memory_root(memory_base) == runtime.export()
            row.update(completion_mode='memory', memory_ack=ack, durable_ack=durable, host_ms=dict(profile.ms),
                channel_metrics=dict(channel.metrics),
                operation_ms=row['prepare_ms']+row['dump_ms']+row['detach_ms']+row['receipts_ms']+
                    row['install_ms']+row['thaw_ms']+sum(profile.ms.values()),
                request_to_durable_ack_ms=row['prepare_ms']+row['dump_ms']+(durable['caller_received_ns']-host_start)/1e6,
                background_tail_ms=max(0, (durable['caller_received_ns']-ack['memory_ns'])/1e6))
            row['request_to_ack_saved_ms'] = row['prepare_ms'] + row['dump_ms'] + (durable['ack_saved_ns'] - host_start) / 1e6
            row['request_to_service_confirmed_ms'] = row['prepare_ms'] + row['dump_ms'] + (durable['service_confirmed_ns'] - host_start) / 1e6
            row['tail_pages'] = sum(r[2]//4096 for r in frame['ranges'])
            row['write_end_to_durable_ack_ms'] = row['request_to_durable_ack_ms'] + row['write_end_to_resume_ms'] - row['pause_wall_ms']
            row['publication_preparation_started_ns'] = preparation_started_ns
            row['publication_preparation_to_resume_ms'] = (resumes[generation]['host_received_ns']-preparation_started_ns)/1e6
            row['publication_preparation_to_durable_ms'] = (durable['caller_received_ns']-preparation_started_ns)/1e6
            rows.append(row)
            layers.append(Path(durable['path']))
            base = task['name']
            pool, binding = next_pool, next_binding
            if generation < args.rounds+1:
                next_pool = Pool(manifest['length'], preserve_ept=True)
                pools.append(next_pool)
                next_binding = next_pool.bind(vm.qmp, writable=True)
                preparation_started_ns = time.time_ns()
                row['next_preparation'] = ctl.prepare(base)
            a9.save(work / f'checkpoint-{generation}-metrics.json', row)
            channel.send(f'finished-{generation}.json', {})
        report(vm, 'CMP_DRAINED')
        channel.send('done.json', {})
        vm.wait('CMP_GUEST_PASS')
        vm.process.wait(timeout=30)
        vm.reader.join(timeout=5)
        assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:', vm.log.read_text())
        expected = bytearray(b'Q' * args.bench_pages*4096)
        for r, row in enumerate(rows):
            raw = work / f'frozen-{r+2}.ext4'
            subprocess.run([str(ROOT / 'target/release/comparison-overlaybd-fixture'), 'unpack', str(raw),
                            *map(str,layers[:r+2])], check=True)
            subprocess.run(['e2fsck','-fn',str(raw)],check=True,capture_output=True)
            payload = work / 'extracted-bench'
            subprocess.run(['debugfs','-R',f'dump /bench {payload}',str(raw)],check=True,capture_output=True)
            first = r*13 % (args.bench_pages-args.pages+1)
            expected[first*4096:(first+args.pages)*4096] = bytes([65+r%26])*args.pages*4096
            assert payload.read_bytes() == expected
            if args.discard_verified_images:
                raw.unlink(); payload.unlink()
        resources = monitor.finish(); monitor = None
        return dict(result='PASS',system=system,completion_mode='memory',work=str(work),rounds=rows,
                    preparation=initial_preparation, resources=resources,independently_verified_snapshots=len(rows))
    finally:
        waiter.shutdown(wait=False, cancel_futures=True)
        if monitor: monitor.finish()
        if vm: vm.close()
        if channel: channel.close()
        if service: service.close()
        for pool in pools: pool.close()
        for path in retained: path.unlink(missing_ok=True)
