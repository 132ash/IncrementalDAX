"""Local replay/re-audit driver for one immutable capture selection."""
import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path

from .graphs import CELLS, TASKS, freeze, load_graphs, read, select


def status(root):
    for journal in sorted(root.glob('sampling/*/*/journal.jsonl')):
        d = journal.parent
        if d.parent.name not in TASKS.values():
            continue
        branches = {}
        verified = Counter()
        total = 0
        for line in journal.open('rb'):
            if not line.endswith(b'\n'):
                continue
            row = json.loads(line)
            name = row.get('branch', '').split('-')[-1]
            op = row['operation']
            if op == 'request_intent':
                total += 1
            if op == 'tool_returned' and row['purpose'] == 'verify':
                verified[row['result']['exit_code']] += 1
            if name:
                turn = row.get('turn') or branches.get(name, ('-',))[0]
                branches[name] = (turn, row.get('purpose', op))
        result = d/'measurement/result.json'
        phase = json.loads(result.read_bytes())['status'] if result.is_file() else 'running'
        print(d.name, phase, 'requests', total, 'branches', len(branches), 'verify exit', dict(verified),
              ' '.join(f'{k}@{turn}:{v}' for k,(turn,v) in list(branches.items())[-4:]) if phase=='running' else '')
    for matrix in sorted(root.glob('runs/*/matrix.json')):
        if matrix.parent.name not in CELLS:
            continue
        state = json.loads(matrix.read_bytes())
        print(matrix.parent.name, ' '.join(a['case']['variant']+'='+a['status'] for a in state['attempts']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('status', 'preview', 'freeze', 'check', 'run', 'report', 'pack', 'export'))
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--target', type=Path)
    parser.add_argument('--first', action='store_true', help='only run the first triple, retained on resume')
    parser.add_argument('--pack', action='store_true', help='archive retired layers between cases')
    parser.add_argument('--retry-reason', help='retain the failed receipt and record the reason on the retry')
    args = parser.parse_args()
    args.root = args.root.resolve()
    if args.stage == 'status':
        status(args.root)
    elif args.stage == 'export':
        from .analysis.export import export
        export(args.root)
    elif args.stage == 'pack':
        from .setup.storage import pack_completed
        pack_completed(args.root, read(args.target))
    elif args.stage in ('preview', 'freeze'):
        plan = freeze(args.root) if args.stage == 'freeze' else select(args.root)
        for row in plan['graphs']:
            print(row['scenario'], row['events_sha256'], row['reason'], row['order'])
        print('Missing', [name for name in plan['missing'] if name in CELLS])
    elif args.stage == 'report':
        from .analysis.report import publish
        publish(args.root, read(args.root/'inputs.json'), *load_graphs(args.root))
    else:
        from .matrix import execute
        asyncio.run(execute(args))


if __name__ == '__main__':
    main()
