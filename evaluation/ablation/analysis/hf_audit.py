"""Recheck a completed HF batch from its sealed graphs, receipts and retained RAM layers.

The default compares both CSVs byte for byte. --export produces a fresh directory
from the same evidence, even if the original result tables are unavailable.
"""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from IDAX_sandbox.scripts.build_manifest import build_identity, provenance
from evaluation.rollout.backends import IDAX, STATIC, VARIANTS
from evaluation.rollout.events import check, identity, load_campaign
from evaluation.rollout.matrix import validate_receipt
from evaluation.rollout.runtime import load_asb_runtime
from evaluation.rollout.vm.damon import STATIC_ARGS, boot_args
from .. import hf_cases
from ..audit import _read, audit_run
from .hf_next import report, write_results


def _inputs(root):
    plan = hf_cases.selected(root / 'cases.csv', archived=True)
    manifest = _read(root / 'inputs.json')
    host = manifest['host']
    check(manifest['stage'] == 'run' and manifest['fair'] is True and manifest['batch'] == root.name
          and manifest['plan'] == plan and host['hostname'] == 'cpu-15' and host['kernel'] == '6.19.9-idax-asb-host'
          and manifest['damon'] == dict(t.split('=') for t in STATIC_ARGS.split()), 'wrong HF batch inputs')
    if (root / 'preflight.json').exists():
        check(_read(root / 'preflight.json') == manifest, 'preflight differs from recorded inputs')
    for flavor in ('integrated', 'upstream'):
        build = manifest['builds'][flavor]
        check(build_identity(build) == build['build_id']
              and all(build[k] == v for k, v in provenance(flavor, fair=True).items()),
              'invalid locked build ' + flavor)

    graphs = {}
    for mode, backends in hf_cases.required(plan).items():
        # Loading the original seal avoids deriving or writing a graph with today's tool code.
        graphs[mode] = load_campaign(root / 'graphs' / mode / 'campaign.json')
        meta, _ = graphs[mode]
        source = plan[0]['source_events_sha256']
        frozen = meta['hf_input'].get('protocol') == 'frozen'
        check(meta['source_events_sha256'] == source and (source == meta['events_sha256']) == frozen
              and (not frozen or (mode == 'image' and meta['network'] == 'offline'))
              and meta['hf_input']['input'] == mode and meta['task_id'] == 'hf-model-inference'
              and meta['strategy'] == 'oracle-tvcache' and meta['resources'] == dict(vcpu=2, memory_mib=8192),
              'wrong HF graph or resources')
        prepared, bases = manifest['prepared'][mode], manifest['base_sha256'][mode]
        check(prepared.keys() == backends and bases.keys() == backends & {STATIC, IDAX}
              and manifest['guest_args'][mode] == dict.fromkeys(backends, boot_args(8192))
              and all(set(b) == {'base.data', 'base.index', 'root.nodes'}
                      and all(len(bytes.fromhex(v)) == 32 for v in b.values()) for b in bases.values()),
              'wrong HF preparation or guest settings')
        if len(bases) == 2:
            check(bases[STATIC] == bases[IDAX] and prepared[STATIC]['root'] != prepared[IDAX]['root'],
                  'different native bases or shared preparation')
    check(manifest['campaign_ids'] == {p['scenario']: identity(graphs[p['input']][0]) for p in plan},
          'sealed graphs differ from manifest')
    return manifest, graphs


def _receipts(root, manifest, graphs):
    load_asb_runtime()
    from run_evaluation_matrix import matrix_fingerprint

    rows, seen, end = [], set(), 0
    runs = root / 'runs'
    check({p.name for p in runs.iterdir() if p.is_dir()} == set(manifest['campaign_ids']),
          'missing or unexpected HF matrix')
    for plan in manifest['plan']:
        name = plan['scenario']
        graph = graphs[plan['input']]
        folder = runs / name
        state = _read(folder / 'matrix.json')
        case, = state['cases']
        context = dict(host=manifest['host'], campaign=graph[0], inputs=identity(manifest))
        check(state['status'] == 'PASS' and state['context'] == context
              and state['fingerprint'] == matrix_fingerprint([case], context)
              and all(case[k] == plan[k] for k in ('scenario', 'variant', 'sequence'))
              and case['backend'] == VARIANTS[plan['variant']] and case['round'] == 1
              and case['hf_input'] == plan['input'] and case['parent_policy'] == plan['parent']
              and case['expected_restores'] == int(plan['restores']), 'different or incomplete matrix ' + name)
        attempts = state['attempts']
        check(attempts and {p.name for p in folder.glob('attempt-*')} ==
              {f'attempt-{i+1:04d}' for i in range(len(attempts))}, 'missing or unrecorded attempt ' + name)
        for n, attempt in enumerate(attempts, 1):
            directory = folder / f'attempt-{n:04d}'
            result = _read(directory / 'result.json')
            status = 'PASS' if n == len(attempts) else 'FAIL'
            check(attempt['attempt'] == n and attempt['case'] == case
                  and bool(attempt.get('retry_reason', '').strip()) == (n > 1)
                  and attempt['status'] == result['status'] == status and attempt['result'] == result,
                  f'{name} attempt {n} out of order, unexplained or changed')
            start = attempt['started_ns']
            finish = attempt.get('finished_ns', start if attempt.get('recovered_from_result') else None)
            check(finish is not None and end <= start <= finish, 'nonserial attempts at ' + name)
            end = finish
            cleanup = result['service_cleanup']
            check(result['run_id'] and result['run_id'] not in seen and cleanup['verified'] is True
                  and cleanup['credentials_removed'] is True and cleanup['unreleased_snapshot_count'] == 0
                  and all(cleanup[k] == [] for k in ('processes', 'mounts', 'errors', 'ublk', 'source_fds',
                                                    'unexpected_vms', 'unreleased_sandbox_handles')),
                  'repeated run or missing cleanup ' + name)
            seen.add(result['run_id'])
            if status == 'FAIL':
                validate_receipt(case, result)
                check(_read(directory / 'pre-run-backing-residency.json')['run_id'] == result['run_id']
                      and any(result.get(k) for k in ('error', 'first_difference', 'receipt_error', 'cleanup_errors')),
                      'missing failure evidence ' + name)
            else:
                rows.append(audit_run(directory, case, result, graph, manifest))
    return rows, len(seen)


def compare_zero(baseline, variant):
    """Pair the single changed VMM with its measured C, independent of case order."""
    fields = ('input', 'parent', 'variant', 'restores')
    def key(row):
        return tuple(row[k] for k in fields)

    row, = variant['plan']
    reference, = [p for p in baseline['plan'] if key(p) == key(row)]
    mode = row['input']
    check(mode in ('image', 'stream') and key(row)[1:] == ('restore', 'C', '6')
          and baseline['batch'] != variant['batch']
          and baseline['campaign_ids'][reference['scenario']] == variant['campaign_ids'][row['scenario']]
          and all(baseline[k] == variant[k] for k in ('host', 'damon'))
          and all(baseline[k][mode][IDAX] == variant[k][mode][IDAX]
                  for k in ('base_sha256', 'guest_args')), 'different HF ZERO control')
    parent, changed = (m['builds']['integrated'] for m in (baseline, variant))
    check(changed.get('parent_build_id') == parent['build_id']
          and parent['artifacts'].keys() == changed['artifacts'].keys()
          and {k for k, v in parent['artifacts'].items()
               if v['sha256'] != changed['artifacts'][k]['sha256']} == {'firecracker'},
          'expected only the Firecracker binary to differ')


def audit(root, *, export=None, baseline=None):
    root = Path(root).resolve(strict=True)
    if export is not None:
        export = Path(export).absolute()
        check(not export.exists() and not export.is_symlink() and not export.resolve().is_relative_to(root),
              'export requires a new directory outside the batch')
    manifest, graphs = _inputs(root)
    if baseline is not None:
        compare_zero(_inputs(Path(baseline).resolve(strict=True))[0], manifest)
    rows, attempts = _receipts(root, manifest, graphs)
    with TemporaryDirectory() as tmp:
        stage = Path(tmp)
        metrics, cuts = write_results(root, rows, graphs, output=stage)
        check(len(metrics) == len(manifest['plan']) and len(cuts) == 3 * len(metrics), 'incomplete HF tables')
        if export is None:
            for name in ('metrics.csv', 'cuts.csv'):
                check((root / name).read_bytes() == (stage / name).read_bytes(), 'changed HF table ' + name)
        else:
            (stage / 'cases.csv').write_text((root / 'cases.csv').read_text())
            (stage / 'report.md').write_text(report(metrics, cuts))
            export.mkdir(parents=True)
            for file in stage.iterdir():
                with (export / file.name).open('xb') as stream:
                    stream.write(file.read_bytes())
    return dict(status='PASS', batch=root.name, attempts=attempts, runs=len(rows), cuts=len(cuts),
                failed_attempts=attempts - len(rows), verified=sum(row['verified'] for row in rows),
                passed=sum(row['passed'] for row in rows), restores=sum(row['physical_restores'] for row in rows))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='completed batch directory containing cases.csv and runs/')
    parser.add_argument('--export', type=Path, help='create a new directory containing the three CSVs and report.md')
    parser.add_argument('--baseline', type=Path, help='check HF ZERO against the original HF batch inputs')
    args = parser.parse_args(argv)
    try:
        print(json.dumps(audit(args.root, export=args.export, baseline=args.baseline)))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
