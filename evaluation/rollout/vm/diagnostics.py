"""Common CLI and warm-cache inputs for the model-free VM checks."""
import json
from pathlib import Path

from ..backends import MAIN_BACKENDS, UPSTREAM, add_a_arguments, backend_options
from ..events import load_campaign
from .target import resolve_target

SMOKE = Path(__file__).resolve().parents[2] / 'workloads/campaigns/offline-smoke/campaign.json'


def diagnostic_args(parser, *, backends=MAIN_BACKENDS, require_target=True, argv=None):
    parser.add_argument('--target', type=Path, required=require_target)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--backends', default=','.join(backends))
    add_a_arguments(parser)
    args = parser.parse_args(argv)
    args.backends = args.backends.split(',')
    if not set(args.backends).issubset(MAIN_BACKENDS):
        parser.error('expected agentenv-upstream or idax-full')
    if (args.a_direct_io or args.a_damon) and UPSTREAM not in args.backends:
        parser.error('A switches require agentenv-upstream')
    args.target = json.loads(args.target.read_bytes()) if args.target else {}
    return args


def diagnostic_target(args, name):
    options = backend_options(args.target, name, args)
    options['drop_host_caches'] = False
    return resolve_target(name, options)


def smoke_campaign():
    meta, _ = load_campaign(SMOKE)
    return meta
