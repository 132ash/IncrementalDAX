"""Three build-bound systems. Only A and C are measured by default."""
UPSTREAM = 'agentenv-upstream'
KERNEL_BASELINE = 'idax-kernel'
IDAX = 'idax-full'
PROFILES = (UPSTREAM, KERNEL_BASELINE, IDAX)
MAIN_BACKENDS = (UPSTREAM, IDAX)
A_DEFAULTS = {'a_direct_io': False, 'a_damon': True}

# Guest settings applied only by the integrated tools image.
GUEST_LIMITS = {
    'tools_readahead_kib': ('/sys/block/vda/queue/read_ahead_kb', 128),
    'root_readahead_kib': ('/sys/block/vdb/queue/read_ahead_kb', 128),
    'percpu_pagelist_high_fraction': ('/proc/sys/vm/percpu_pagelist_high_fraction', 128),
}

# From the locked AgentENV config/default.toml. Keep the shipped reclaim
# parameters on both sides of the switch, changing only enabled.
RECLAIM = ('damon_reclaim.min_age=60000000 damon_reclaim.quota_ms=100 '
           'damon_reclaim.quota_sz=1073741824 damon_reclaim.quota_reset_interval_ms=1000 '
           'damon_reclaim.wmarks_high=900 damon_reclaim.wmarks_mid=700 damon_reclaim.wmarks_low=200 '
           'damon_reclaim.skip_anon=Y damon_reclaim.wmarks_interval=5000000')

FULL_ENV = dict(IDAX_INCREMENTAL_SEAL='on', IDAX_BROKER_IMPL='rust',
                IDAX_NATIVE_COMBINED_START='on', IDAX_COMPACT_MODE='auto',
                IDAX_COMPACT_SELECTIVE='on', IDAX_CAPTURE_HANDOFF='on', IDAX_RAM_ZEROED='on')


def add_a_arguments(parser):
    parser.add_argument('--a-direct-io', choices=('on', 'off'),
                        help='A only: O_DIRECT on read-only OverlayBD root layers (default off)')
    parser.add_argument('--a-damon', choices=('on', 'off'),
                        help='A only: guest DAMON reclaim (upstream default on)')


def a_options(target, args=None):
    """Use real booleans in JSON. Never coerce a string such as "off" to True."""
    values = {}
    for key, default in A_DEFAULTS.items():
        value = target.get(key, default)
        if type(value) is not bool:
            raise ValueError(key + ' must be a JSON boolean')
        override = getattr(args, key, None)
        values[key] = (override == 'on') if override is not None else value
    return values


def diagnostic_args(parser):
    add_a_arguments(parser)
    args = parser.parse_args()
    selected = args.backends.split(',')
    if not set(selected).issubset(MAIN_BACKENDS):
        parser.error('expected agentenv-upstream or idax-full')
    if (args.a_direct_io or args.a_damon) and UPSTREAM not in selected:
        parser.error('A switches require agentenv-upstream')
    return args


def backend_options(target, name, args):
    """Apply per-backend JSON overrides first, then explicit CLI switches."""
    options = dict(target)
    overrides = options.pop('backends', {})
    options.update(overrides.get(name, {}))
    if name == UPSTREAM:
        options.update(a_options(options, args))
    return options


def require_upstream(name):
    if name != UPSTREAM:
        raise ValueError('sampling, continuation and reference replay require ' + UPSTREAM)
    return get_profile(name)


def get_profile(name, *, a_direct_io=False, a_damon=True):
    if name not in PROFILES:
        raise ValueError('unknown MicroVM backend: ' + name)
    if type(a_direct_io) is not bool or type(a_damon) is not bool:
        raise ValueError('A settings must be booleans')
    native = name == IDAX
    reclaim = name == UPSTREAM and a_damon
    direct = name == UPSTREAM and a_direct_io
    boot = 'damon_reclaim.enabled=' + ('Y' if reclaim else 'N')
    if not native:
        boot += ' ' + RECLAIM
    return dict(name=name, isolation='microvm', storage_mode='idax' if native else 'overlaybd',
                build_flavor='integrated' if native else 'upstream',
                kernel_flavor='upstream' if name == UPSTREAM else 'integrated',
                env=dict(FULL_ENV) if native else {}, ksm=False, ksm_policy='default', ksm_settings={},
                damon=reclaim, boot_args_append=boot,
                lower_direct_io=native or direct, upper_direct_io=native, body_direct_io=native,
                durable_flush=True if native else 'unknown', free_page_reporting='unknown')
