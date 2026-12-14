"""AgentENV frozen-task checks, isolated replay and read-only reporting."""
import argparse
import json
from pathlib import Path
import signal
import sys

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'configs/platform-prettier6604.json'


def interrupted(signum, frame):
    raise RuntimeError(f'workflow interrupted: {signum}')


def main():
    # New experiments share one registry/runtime; frozen commands retain their defaults.
    commands={'evaluation':'run_evaluation_matrix','density':'host_density',
              'sensitivity':'run_sensitivity_and_isolation','profile':'profile_workload',
              'paper':'export_paper_artifacts'}
    if len(sys.argv)>1 and sys.argv[1] in commands:
        import importlib
        return importlib.import_module(commands[sys.argv[1]]).main(sys.argv[2:])
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in commands:sub.add_parser(name,help='Unified evaluation '+name+' entrypoint')
    for name in ('check', 'run'):
        child = sub.add_parser(name)
        child.add_argument('config', nargs='?', type=Path, default=CONFIG)
        child.add_argument('--backend', choices=('agentenv',))
        child.add_argument('--checkpoint-after')
        child.add_argument('--storage', choices=('isolated',))
        if name == 'check':
            child.add_argument('--offline', action='store_true')
        else:
            child.add_argument('--persistent-seed', type=Path,
                               help='Fresh input prepared by the host workflow')
    child = sub.add_parser('report')
    child.add_argument('run_dir', type=Path)
    child.add_argument('--output', type=Path, required=True)
    child = sub.add_parser('resources')
    child.add_argument('--config-home', type=Path, default=ROOT/'runtime/config')
    child.add_argument('--output', type=Path, required=True)
    child = sub.add_parser('deployment')
    child.add_argument('--offline', action='store_true')
    child.add_argument('--output', type=Path, required=True)
    child = sub.add_parser('retain')
    child.add_argument('run_dir', type=Path)
    child.add_argument('--reason', required=True)
    args = parser.parse_args()
    try:
        if args.command in ('resources', 'deployment', 'retain'):
            from platform_management import resources, deployment, retain
            if args.command == 'resources':
                result = resources(args.config_home, args.output)
            elif args.command == 'deployment':
                result = deployment(args.output, args.offline)
            else:
                result = retain(args.run_dir, args.reason)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        from platform_tasks import configuration, preflight, report, run
        if args.command == 'report':
            out = report(args.run_dir.resolve(), args.output.resolve())
            print('status=PASS result_dir='+str(out))
            return 0
        cfg = configuration(args.config, args.backend, args.checkpoint_after, args.storage)
        if args.command == 'run':
            return run(cfg, persistent_seed=args.persistent_seed) if args.persistent_seed else run(cfg)
        print(json.dumps(preflight(cfg, args.offline), indent=2))
        return 0
    except Exception as exc:
        print('status=FAIL reason='+str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
