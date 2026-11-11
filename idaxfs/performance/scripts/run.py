#!/usr/bin/env python3
"""Paired current-IDAX/OverlayBD comparisons on ordinary agent file commands."""
import argparse
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from workloads import ROOT, CASES, manifest
from cleanup import save, retain, inactive


def schedule(apps, counts, rounds, memory_rounds):
    rows = []
    for mode, repeats in [('timing', rounds), ('memory', memory_rounds)]:
        for count in counts:
            for app in apps:
                for repeat in range(1, repeats + 1):
                    systems = ['idax', 'overlaybd'] if repeat % 2 else ['overlaybd', 'idax']
                    for system in systems:
                        rows.append(dict(app=app, vms=count, mode=mode, repeat=repeat, system=system))
    return rows


def artifact(path):
    st = path.stat()
    return dict(path=str(path), bytes=st.st_size, mtime_ns=st.st_mtime_ns)


def environment():
    return dict(kernel=os.uname().release,
        modules={p.parent.name: p.read_text().strip() for p in Path('/sys/module').glob('kvm*/srcversion')},
        ksm=Path('/sys/kernel/mm/ksm/run').read_text().strip(),
        governors={str(p): p.read_text().strip() for p in sorted(Path('/sys/devices/system/cpu/cpufreq').glob('policy*/scaling_governor'))})


def write_setting(path, value):
    subprocess.run(['sudo', '-n', 'tee', str(path)], input=str(value) + '\n', text=True,
                   stdout=subprocess.DEVNULL, check=True)


@contextmanager
def owned_runtime(output):
    work = Path(tempfile.mkdtemp(prefix='agent-compare-', dir=ROOT / 'runtime/runs'))
    try:
        yield work
    finally:
        # Leave the directory available for recovery if a producer is still alive.
        inactive([work])
        subprocess.run(['sudo', '-n', 'chown', '-R', f'{os.getuid()}:{os.getgid()}', str(work)], check=True)
        shutil.rmtree(work)
        save(output / 'runtime-cleanup.json', dict(path=str(work), removed=not work.exists()))


@contextmanager
def measurement_environment(output):
    before = environment()
    save(output / 'environment-before.json', before)
    loaded = False
    try:
        users = subprocess.run(['sudo', '-n', 'fuser', '/dev/kvm'], capture_output=True, text=True)
        if users.returncode == 0:
            raise RuntimeError('KVM has active users; run comparisons when the host is idle')
        if users.returncode != 1 or users.stderr.strip():
            raise RuntimeError('cannot inspect KVM users: ' + users.stderr)
        prototype = ROOT / 'build/host-kvm/source/arch/x86/kvm/kvm.ko'
        expected = subprocess.check_output(['modinfo', '-F', 'srcversion', str(prototype)], text=True).strip()
        if before['modules'].get('kvm') != expected:
            installed = subprocess.check_output(['modinfo', '-F', 'srcversion', 'kvm'], text=True).strip()
            if before['modules'].get('kvm') != installed:
                raise RuntimeError('loaded KVM is neither the installed version nor this build; retain its current state')
            subprocess.run(['bash', str(ROOT / 'linux/host-kvm/modules.sh'), 'load'], check=True)
            loaded = True
        write_setting('/sys/kernel/mm/ksm/run', 0)
        for path in before['governors']:
            write_setting(path, 'performance')
        save(output / 'environment-during.json', environment())
        yield
    finally:
        errors = []
        for path, value in [('/sys/kernel/mm/ksm/run', before['ksm']), *before['governors'].items()]:
            try:
                write_setting(path, value)
            except Exception as error:
                errors.append(str(error))
        if loaded:
            try:
                subprocess.run(['bash', str(ROOT / 'linux/host-kvm/modules.sh'), 'restore'], check=True)
            except Exception as error:
                errors.append(str(error))
        after = environment()
        save(output / 'environment-after.json', dict(before=before, after=after,
            restored=before == after, errors=errors))
        if before != after or errors:
            raise RuntimeError('environment restoration failed; see environment-after.json')


def source_paths(args):
    paths = {app: args.sources / app for app in args.apps}
    if 'prettier' in paths and not paths['prettier'].exists():
        paths['prettier'] = ROOT / 'build/prettier-6604/testbed'
    return paths


def preflight(args, sources):
    artifacts = [args.kernel, args.baseline, ROOT / 'build/qemu/qemu-system-x86_64',
        ROOT / 'runtime/images/guest-root.ext4', ROOT / 'build/host-kvm/source/arch/x86/kvm/kvm.ko']
    artifacts += [args.binaries / name for name in (
        'idax-control', 'idax-overlaybd', 'idax-read-view', 'idax-filesystem-fixture', 'comparison-overlaybd-fixture')]
    missing = [str(path) for path in artifacts if not path.is_file()]
    missing += [str(path) for path in sources.values() if not path.is_dir()]
    if missing:
        raise RuntimeError('missing inputs/builds:\n' + '\n'.join(missing))
    for app, source in sources.items():
        subprocess.run(['git', '-C', str(source), 'cat-file', '-e', manifest(app)['base_commit'] + '^{commit}'], check=True)
    # Source/build timestamps catch the common mistake of testing a stale kernel/backend.
    source_root = args.build_source_root
    kernel_sources = list((source_root / 'linux/idax').glob('*.[ch]')) + list((source_root / 'linux/patches').glob('*.patch'))
    rust_sources = list((source_root / 'src').rglob('*.rs')) + [source_root / 'Cargo.toml', source_root / 'Cargo.lock']
    for binary, sources_for_binary in [(args.kernel, kernel_sources), (args.binaries / 'idax-overlaybd', rust_sources)]:
        newer = [str(path.relative_to(source_root)) for path in sources_for_binary if path.stat().st_mtime_ns > binary.stat().st_mtime_ns]
        if newer:
            raise RuntimeError(f'rebuild {binary}; newer source files: {newer}')
    return [artifact(path) for path in artifacts]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apps', nargs='+', choices=CASES, default=list(CASES))
    parser.add_argument('--vms', nargs='+', type=int, choices=(1, 4), default=[1, 4])
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--memory-rounds', type=int, default=3)
    parser.add_argument('--base-cache', choices=('natural', 'evict'), default='natural',
                        help='retain preparation cache, or evict fixture cache before each group')
    parser.add_argument('--overlaybd-compat-device', action='store_true',
                        help='historical control with an unused IDAX PCI device; default is pure OverlayBD')
    parser.add_argument('--filesystem-mib', type=int, choices=(256, 1024), default=1024)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--sources', type=Path, default=ROOT / 'build/agent-sources')
    parser.add_argument('--binaries', type=Path, default=ROOT / 'target/release')
    parser.add_argument('--build-source-root', type=Path, default=ROOT,
                        help='source snapshot used to build frozen comparison artifacts')
    parser.add_argument('--kernel-append', default='')
    parser.add_argument('--in-process-controller', action='store_true',
                        help='diagnostic reuse of one controller; default launches a fresh controller per group')
    parser.add_argument('--kernel', type=Path, default=ROOT / 'build/kernel-basic/arch/x86/boot/bzImage')
    parser.add_argument('--baseline', type=Path, default=ROOT / 'build/agentenv-durable-target/release/uvm-ublk-daemon')
    parser.add_argument('--dry-run', action='store_true', help='print workload and schedule; never create images or start VMs')
    args = parser.parse_args()
    if min(args.rounds, args.memory_rounds) < 0 or args.rounds + args.memory_rounds == 0:
        parser.error('round counts must be nonnegative with at least one observation')
    if len(set(args.apps)) != len(args.apps) or len(set(args.vms)) != len(args.vms):
        parser.error('apps and vms must be distinct')
    conditions = schedule(args.apps, args.vms, args.rounds, args.memory_rounds)
    plan = dict(schema=1, status='PLANNED', systems=['idax', 'overlaybd'],
        implementation='current working tree and current release build',
        vm=dict(vcpus=4, ram_mib=3072, filesystem_bytes=args.filesystem_mib << 20, pool='sparse, on demand',
                vcpu_host_cpus=list(range(2, 34, 2)), control_cpus=[34, 36, 38, 40, 42]),
        checkpoints_per_worker=2, timing_rounds=args.rounds, memory_rounds=args.memory_rounds,
        base_cache=args.base_cache,
        overlaybd_device='idax-compat' if args.overlaybd_compat_device else 'none',
        ublk_overrides={key: os.environ[key] for key in ('IDAX_UBLK_DEPTH', 'IDAX_UBLK_BUFFER_BYTES') if key in os.environ},
        build_source_root=str(args.build_source_root), kernel_append=args.kernel_append,
        controller='reused' if args.in_process_controller else 'fresh process per group',
        workloads=[manifest(app) for app in args.apps], schedule=conditions,
        groups=len(conditions), vm_starts=sum(row['vms'] for row in conditions))
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return
    if args.output is None:
        parser.error('--output is required for measurements')
    args.output = args.output.resolve()
    for name in ('sources', 'binaries', 'kernel', 'baseline', 'build_source_root'):
        setattr(args, name, getattr(args, name).resolve())
    sources = source_paths(args)
    identities = preflight(args, sources)
    from prepare import prepare, evict_base_cache
    from session import sample
    args.output.mkdir(parents=True, exist_ok=False)
    shutil.copytree(ROOT / 'performance/scripts', args.output / 'harness',
                    ignore=shutil.ignore_patterns('__pycache__'))
    save(args.output / 'plan.json', plan)
    save(args.output / 'builds.json', dict(artifacts=identities,
        revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        worktree=subprocess.check_output(['git', 'status', '--short'], cwd=ROOT, text=True)))
    os.environ.update(IDAX_BLOCK_TRANSPORT='ublk', IDAX_HOST_WRITEBACK='shared')
    original_affinity = os.sched_getaffinity(0)
    rows = []
    try:
        os.sched_setaffinity(0, {34, 36, 38, 40, 42})
        with ExitStack() as stack:
            lock = stack.enter_context((ROOT / 'build/index-mmap-measure.lock').open('a+'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rootfs = stack.enter_context((ROOT / 'runtime/images/rootfs.lock').open('a+'))
            fcntl.flock(rootfs, fcntl.LOCK_SH | fcntl.LOCK_NB)
            stack.enter_context(measurement_environment(args.output))
            with owned_runtime(args.output) as work:
                inputs = {}
                for app in args.apps:
                    inputs[app] = work / app
                    prepare(app, sources[app], inputs[app], args.binaries, args.filesystem_mib << 20)
                    dst = args.output / 'inputs' / app
                    dst.mkdir(parents=True)
                    shutil.copy2(inputs[app] / 'workload.json', dst / 'workload.json')
                    shutil.copy2(inputs[app] / 'preparation.json', dst / 'preparation.json')
                    shutil.copytree(inputs[app] / 'tools', dst / 'tools', ignore=shutil.ignore_patterns('rg'))
                    shutil.copytree(inputs[app] / 'expected', dst / 'expected')
                for condition in conditions:
                    label = '{app}-{vms}vm-{mode}-{repeat}-{system}'.format(**condition)
                    output, run = args.output / 'samples' / label, work / 'sample'
                    if args.base_cache == 'evict':
                        cache = evict_base_cache(inputs[condition['app']])
                        cache_dir = args.output / 'cache-control'
                        cache_dir.mkdir(exist_ok=True)
                        save(cache_dir / (label + '.json'), dict(files=cache, result='PASS'))
                    print('START', label, flush=True)
                    try:
                        if args.in_process_controller:
                            row = sample(run, output, inputs[condition['app']], condition, args)
                        else:
                            request = work / 'sample-request.json'
                            request.write_text(json.dumps(dict(work=run, output=output,
                                inputs=inputs[condition['app']], condition=condition, args=vars(args)), default=str))
                            subprocess.run([sys.executable, str(ROOT / 'performance/scripts/sample.py'), str(request)], check=True)
                            row = json.loads((output / 'summary.json').read_text())
                        rows.append(row)
                        save(args.output / 'summary.json', dict(status='RUNNING', samples=rows))
                    finally:
                        if run.exists():
                            output.mkdir(parents=True, exist_ok=True)
                            # The stock daemon owns a few files as root.
                            subprocess.run(['sudo', '-n', 'chown', '-R', f'{os.getuid()}:{os.getgid()}', str(run)], check=True)
                            records = retain(run, output / 'records.tar.xz')
                            inactive([run])
                            shutil.rmtree(run)
                            save(output / 'records.json', dict(files=records, runtime_removed=True))
                    print('PASS', label, flush=True)
        save(args.output / 'summary.json', dict(status='PASS', samples=rows))
    except BaseException as error:
        save(args.output / 'summary.json', dict(status='FAIL', error=str(error), samples=rows))
        raise
    finally:
        os.sched_setaffinity(0, original_affinity)


if __name__ == '__main__':
    main()
