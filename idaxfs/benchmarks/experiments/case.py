#!/usr/bin/env python3
"""One isolated VM for a durable checkpoint or the complete I/O matrix."""
import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'benchmarks/support'))
KINDS = ('small-prepared', 'small-immediate', 'large-prepared', 'large-immediate',
         'mapped-prepared', 'mapped-immediate', 'read', 'write', 'sustained', 'burst')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--system', choices=('idax', 'overlaybd'), required=True)
    p.add_argument('--kind', choices=KINDS, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--seconds', type=float, default=3)
    p.add_argument('--checkpoints', type=int, default=1, help='verified generations per VM')
    p.add_argument('--measure-copy', action='store_true', help='time full mapped copy after page touches')
    p.add_argument('--profile', action='store_true', help='separate read/write CPU-stack diagnostic')
    p.add_argument('--next-fsync', action='store_true', help='immediately modify one page and fsync after memory resume')
    p.add_argument('--cold-only', action='store_true', help='repeat cache-validated stream reads without the hot matrix')
    p.add_argument('--preserve-ept', action='store_true')
    p.add_argument('--completion-mode', choices=('durable','memory'), default='durable')
    p.add_argument('--core', action='store_true', help='one-file 1/4-thread direct-content verification')
    p.add_argument('--post-resume-seconds', type=float, default=0)
    p.add_argument('--write-modes', default='4,6,7,8', help='core write mode selection for paired rechecks')
    p.add_argument('--resource-detail', action='store_true')
    p.add_argument('--threads', help='override the core thread list for a targeted recheck')
    p.add_argument('--read-sizes', default='4096,65536', help='core read sizes in bytes')
    p.add_argument('--kernel-append', default='', help='guest parameters for directed writeback measurements')
    args = p.parse_args()
    if args.checkpoints < 1:
        p.error('--checkpoints must be positive')
    os.environ.setdefault("IDAX_BLOCK_TRANSPORT", "ublk")
    if args.preserve_ept and (args.system != 'idax' or args.kind in ('read', 'write', 'sustained', 'burst')):
        p.error('--preserve-ept selects an IDAX isolated checkpoint')
    if args.completion_mode == 'memory' and (args.system != 'idax' or not args.kind.endswith('immediate')):
        p.error('memory selects an IDAX immediate checkpoint')
    system = 'overlaybd' if args.system == 'overlaybd' else 'a14'
    inplace = args.system == 'idax'
    if args.kind in ('read', 'write', 'sustained', 'burst'):
        os.environ['IDAX_BENCH_DIRECT_VERIFY'] = '1'
        import access
        access.runner.SETTINGS.update(inplace_seal=inplace, preserve_ept=inplace,
                                      measure_copy=args.measure_copy,
                                      profile=args.profile,
                                      write_modes=args.write_modes,
                                      cold_only=args.cold_only,
                                      ram_mib=3072 if inplace else 4096,
                                      resource_detail=args.resource_detail)
        if args.core:
            access.runner.SETTINGS.update(files=1, direct_verify=True, read_layouts=['same'],
                write_modes=args.write_modes, read_sizes=[int(v) for v in args.read_sizes.split(',')])
        sys.argv = [__file__, '--kind', args.kind if args.kind in ('read', 'write') else 'checkpoint',
            '--system', system, '--seconds', str(args.seconds), '--threads', args.threads or ('1,4' if args.core else '1,4,16'),
            '--sizes', args.read_sizes, '--rounds', str(args.checkpoints),
            '--kernel-append', args.kernel_append,
            '--trajectory', args.kind if args.kind in ('sustained', 'burst') else 'none',
            '--output', str(args.output.resolve())]
        access.main()
        return
    import transaction as bench
    from baseline_runtime import install
    cpus = list(range(2, 44, 2))
    original = bench.a9.VM

    class VM(original):
        def __init__(self, *a, **kw):
            kw['extra_args'] = list(kw.get('extra_args', ())) + ['-smp', '16', '-m', '3072' if inplace else '4096']
            super().__init__(*a, **kw)
            for cpu in self.qmp.execute('query-cpus-fast'):
                os.sched_setaffinity(cpu['thread-id'], {cpus[cpu['cpu-index']]})
            bench.a9.save(self.work / 'affinity.json', dict(vcpu_host_cpus=cpus[:16], other_host_cpus=cpus[16:]))

    bench.a9.VM = VM
    install(bench, ROOT, ROOT / 'build/agentenv-durable-target/release/uvm-ublk-daemon', fingerprint=False)
    original_run = bench.a9.run
    def run(*command, **kwargs):
        if Path(command[0]).name == 'idax-shared-fixture':
            command = (ROOT / 'target/release/idax-shared-fixture', *command[1:])
        return original_run(*command, **kwargs)
    bench.a9.run = run
    os.sched_setaffinity(0, cpus[16:])
    sys.argv = [__file__, '--systems', system, '--mib', '1024', '--bench-pages', '65536',
        '--pages', '64' if args.kind.startswith('small-') else '65536', '--rounds', str(args.checkpoints),
        '--write-api', 'mmap' if args.kind.startswith('mapped') else 'pwrite',
        '--discard-verified-images', '--output', str(args.output.resolve())]
    if args.kind.endswith('prepared'):
        sys.argv.append('--presync')
    if inplace:
        sys.argv.append('--inplace-seal')
    if args.preserve_ept or args.completion_mode == 'memory':
        sys.argv.append('--preserve-ept')
    sys.argv += ['--completion-mode', args.completion_mode, '--post-resume-seconds', str(args.post_resume_seconds)]
    if args.resource_detail:
        sys.argv.append('--resource-detail')
    if args.measure_copy:
        sys.argv.append('--measure-copy')
    if args.next_fsync:
        if args.completion_mode != 'memory':
            p.error('--next-fsync requires memory completion')
        sys.argv.append('--next-fsync')
    bench.main()


if __name__ == '__main__':
    main()
