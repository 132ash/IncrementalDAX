"""Build-bound systems and the variants sharing each build."""
UPSTREAM = 'agentenv-upstream'
DROP = 'agentenv-drop'
KERNEL_BASELINE = 'idax-kernel'
IDAX = 'idax-full'
STATIC = 'idax-static'
VARIANTS = {'A': UPSTREAM, 'A-drop': DROP, 'S': STATIC, 'C': IDAX}
PROFILES = (*VARIANTS.values(), KERNEL_BASELINE)
MAIN_BACKENDS = (UPSTREAM, IDAX)
A_DEFAULTS = {'a_direct_io': False, 'a_damon': True}
ZERO_POLICY = 'zero-residency-v1'


def ablation_policy(backend, *, lower_direct=False, fair=False):
    if backend not in VARIANTS.values():
        raise ValueError('unknown ablation backend: ' + backend)
    if type(fair) is not bool:
        raise ValueError('fair must be a JSON boolean')
    if lower_direct and not fair and backend != UPSTREAM:
        raise ValueError('the lower-direct control requires upstream AgentENV')
    variant = next(k for k, v in VARIANTS.items() if v == backend)
    return dict(variant='A-lower' if lower_direct and not fair else variant,
                host_cache_policy=ZERO_POLICY,
                guest_cache_policy='sync-drop-1' if backend == DROP else 'natural',
                **({'fair': True} if fair else {}))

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
        value = target.get(key, True if target.get('fair') else default)
        if type(value) is not bool:
            raise ValueError(key + ' must be a JSON boolean')
        override = getattr(args, key, None)
        values[key] = (override == 'on') if override is not None else value
    return values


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


def get_profile(name, *, a_direct_io=None, a_damon=True, fair=False):
    if name not in PROFILES:
        raise ValueError('unknown MicroVM backend: ' + name)
    if a_direct_io is None:
        a_direct_io = fair
    if type(fair) is not bool or type(a_direct_io) is not bool or type(a_damon) is not bool:
        raise ValueError('A settings must be booleans')
    native = name in (IDAX, STATIC)
    upstream = name in (UPSTREAM, DROP)
    if fair and (not a_direct_io or not a_damon or name not in VARIANTS.values()):
        raise ValueError('fair ablation requires Direct I/O and DAMON for all four backends')
    if not fair and name == DROP and (a_direct_io or not a_damon):
        raise ValueError('A-drop requires the locked upstream settings')
    reclaim = fair or (upstream and a_damon)
    direct = name == UPSTREAM and a_direct_io
    env = dict(FULL_ENV) if native else {}
    if fair and native:
        mapping = 'off' if name == STATIC else 'on'
        env.update(IDAX_INCREMENTAL_DAX=mapping, IDAX_CAPTURE_HANDOFF=mapping)
    elif name == STATIC:
        env['IDAX_INCREMENTAL_SEAL'] = 'off'
    if fair:
        from .vm.damon import STATIC_ARGS
        boot = STATIC_ARGS
    else:
        boot = 'damon_reclaim.enabled=' + ('Y' if reclaim else 'N')
        if not native:
            boot += ' ' + RECLAIM
    return dict(name=name, isolation='microvm', storage_mode='idax' if native else 'overlaybd',
                build_flavor='integrated' if native else 'upstream',
                kernel_flavor='upstream' if upstream else 'integrated',
                env=env, ksm=False, ksm_policy='default', ksm_settings={},
                damon=reclaim, boot_args_append=boot,
                lower_direct_io=native or direct or fair, upper_direct_io=native or fair,
                body_direct_io=native or fair, durable_flush=True if native else 'unknown',
                free_page_reporting=True if fair else 'unknown', **({'fair': True} if fair else {}))
