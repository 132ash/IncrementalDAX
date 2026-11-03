#!/usr/bin/env python3
"""Validate allocation rollback and terminal BIO errors in independent KASAN VMs."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
HERE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kernel', type=Path, default=Path('build/kernel-kasan/arch/x86/boot/bzImage'))
    p.add_argument('--host', type=Path, default=Path('target/release'))
    p.add_argument('--output', type=Path, default=ROOT/'results'/f'writeback-faults-{time.time_ns()}')
    p.add_argument('--cases', nargs='+', choices=('alloc1', 'alloc67', 'alloc131', 'bio2'),
                   default=['alloc1', 'alloc67', 'alloc131', 'bio2'])
    p.add_argument('--cpus', default=','.join(map(str, range(65, 107, 2))))
    p.add_argument('--vcpus', type=int, default=16)
    p.add_argument('--dry-run', action='store_true')
    args = p.parse_args()
    cpus = [int(cpu) for cpu in args.cpus.split(',')]
    assert len(cpus) > args.vcpus and len(cpus) == len(set(cpus))
    output = (ROOT/args.output).resolve()
    if args.dry_run:
        print(json.dumps(dict(kernel=str(ROOT/args.kernel), host=str(ROOT/args.host),
            output=str(output), cases=args.cases, vcpus=args.vcpus, cpus=cpus,
            completion='P11_FAULT_PASS then immediate shutdown; no checkpoint')))
        return
    output.mkdir(parents=True, exist_ok=False)
    assert set(cpus) <= os.sched_getaffinity(0)
    os.sched_setaffinity(0, cpus[args.vcpus:])
    artifacts = output/'artifacts'
    artifacts.mkdir()
    sources = {'bzImage': ROOT/args.kernel, 'idax-overlaybd': ROOT/args.host/'idax-overlaybd'}
    for name, source in sources.items():
        shutil.copy2(source, artifacts/name)
        assert digest(source) == digest(artifacts/name)
    probe = artifacts/'p11-writeback-faults'
    subprocess.run(['cc', '-O2', '-g', '-Wall', '-Wextra', '-Werror', '-static',
                    '-I', str(ROOT/'linux/idax'), str(HERE/'writeback_faults.c'), '-o', str(probe)], check=True)
    artifact_hashes = {name: digest(artifacts/name) for name in (*sources, probe.name)}
    source_hashes = {name: digest(HERE/name) for name in
                     ('fault_validate.py', 'fault_guest.py', 'fault_init.sh', 'writeback_faults.c')}
    (output/'artifacts.json').write_text(json.dumps(dict(artifacts=artifact_hashes,
        sources=source_hashes, qemu_sha256=digest(ROOT/'build/qemu/qemu-system-x86_64'),
        fixture_sha256=digest(ROOT/'target/debug/idax-filesystem-fixture')), indent=2)+'\n')
    sys.path.insert(0, str(ROOT/'tests/guest/filesystem'))
    spec = importlib.util.spec_from_file_location('p11_a14_fault', ROOT/'tests/guest/filesystem/run.py')
    suite = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(suite)
    original_fixture = suite.fixture
    suite.fixture = lambda work: original_fixture(work, image_mib=64)
    summaries = []
    for case in args.cases:
        mode = 'alloc' if case.startswith('alloc') else 'bio'
        interval = int(case.removeprefix(mode))
        work = ROOT/'runtime/runs'/f'p11-fault-{case}-{time.time_ns()}'
        work.mkdir()
        (work/'reports').mkdir()
        target = output/case
        target.mkdir()
        print('START', case, work, flush=True)
        start = time.monotonic()
        vm = service = None
        record = dict(case=case, mode=mode, interval=interval, work=str(work), result='INCOMPLETE')
        try:
            with (ROOT/'runtime/images/rootfs.lock').open('a+') as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                manifest = suite.normalized_fixture(work)
                service = suite.OverlayService(artifacts/'idax-overlaybd', work/'overlay', manifest['length'])
                guest = work/'fault-guest.py'
                shutil.copy2(HERE/'fault_guest.py', guest)
                init = work/'fault-init.sh'
                init.write_text((HERE/'fault_init.sh').read_text().replace(
                    '/host/tests/functional/fault_guest.py',
                    '/host/'+str(guest.relative_to(ROOT))))
                suite.save(work/'config.json', dict(mode=mode, interval=interval,
                    resident_pages=manifest['length']//4096,
                    probe='/host/'+str(probe.relative_to(ROOT))))
                vm = suite.VM(work, 'kasan', suite.initrd(work, 'A14', str(init.relative_to(ROOT))),
                    suite='A14', drives=[service.drive], kernel_path=artifacts/'bzImage',
                    # Only the marked fsync task may consume injected failures;
                    # keep its dirty backlog deterministic as background speeds change.
                    kernel_append='loglevel=8 upper.background_enabled=0', extra_args=['-smp', str(args.vcpus), '-m', '2048',
                        '-fsdev', f'local,id=reports,path={work / "reports"},security_model=none',
                        '-device', 'virtio-9p-pci,fsdev=reports,mount_tag=reports'])
                vcpus = vm.qmp.execute('query-cpus-fast')
                for cpu in vcpus:
                    os.sched_setaffinity(cpu['thread-id'], {cpus[cpu['cpu-index']]})
                suite.save(work/'table1.json', vm.manager.publish(manifest))
                vm.qmp.execute('cont')
                vm.wait('P11_FAULT_PASS', timeout=300)
                vm.process.wait(timeout=30)
                vm.reader.join(timeout=5)
                assert vm.process.returncode == 0
                log = vm.log.read_text()
                assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than', log)
                evidence = json.loads((work/'reports/fault-report.json').read_text())
                assert evidence['result'] == 'PASS'
                assert evidence['mode'] == mode and evidence['interval'] == interval
                record.update(result='PASS', seconds=time.monotonic()-start, guest=evidence,
                    expected_terminal_io_error=mode == 'bio', checkpoint_attempted=False,
                    vcpu_host_cpus=cpus[:args.vcpus], backend_cpus=cpus[args.vcpus:])
        except BaseException as error:
            record.update(result='FAIL', error=repr(error), seconds=time.monotonic()-start)
            raise
        finally:
            if vm:
                vm.close()
            if service:
                service.close()
            for name in ('main.log', 'main-kvm.log', 'overlay/service.log', 'reports/fault-report.json'):
                source = work/name
                if source.exists():
                    shutil.copy2(source, target/Path(name).name)
            (target/'summary.json').write_text(json.dumps(record, indent=2)+'\n')
            summaries.append(record)
            (output/'summary.json').write_text(json.dumps(dict(
                result=('FAIL' if any(s['result'] == 'FAIL' for s in summaries) else
                        'PASS' if len(summaries) == len(args.cases) else 'INCOMPLETE'),
                cases=summaries, artifacts=artifact_hashes), indent=2)+'\n')
        print('PASS', case, flush=True)


if __name__ == '__main__':
    main()
