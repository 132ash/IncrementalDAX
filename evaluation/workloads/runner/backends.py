"""Build-bound systems and the variants sharing each build."""
UPSTREAM = 'agentenv-upstream'
IDAX = 'idax-full'
STATIC = 'idax-static'
DEMAND = 'idax-demand'
BRANCH_VARIANTS = {'A': UPSTREAM, 'S': STATIC, 'M': DEMAND, 'C': IDAX}
PROFILES = tuple(BRANCH_VARIANTS.values())
NATIVE_BACKENDS = (STATIC, DEMAND, IDAX)
MAIN_BACKENDS = (UPSTREAM, IDAX)
A_DEFAULTS = {'a_direct_io': False, 'a_damon': True}
ZERO_POLICY = 'zero-residency-v1'


def ablation_policy(backend, *, lower_direct=False, fair=False):
    if backend not in PROFILES:
        raise ValueError('unknown ablation backend: ' + backend)
    if type(fair) is not bool:
        raise ValueError('fair must be a JSON boolean')
    if lower_direct and not fair and backend != UPSTREAM:
        raise ValueError('the lower-direct control requires upstream AgentENV')
    variant = next(k for k, v in BRANCH_VARIANTS.items() if v == backend)
    return dict(variant='A-lower' if lower_direct and not fair else variant,
                host_cache_policy=ZERO_POLICY,
                guest_cache_policy='natural',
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
    native = name in NATIVE_BACKENDS
    upstream = name == UPSTREAM
    if fair and (not a_direct_io or not a_damon):
        raise ValueError('fair ablation requires Direct I/O and DAMON for all backends')
    reclaim = fair or (upstream and a_damon)
    direct = name == UPSTREAM and a_direct_io
    env = dict(FULL_ENV) if native else {}
    if native and (fair or name == DEMAND):
        mapping = 'off' if name == STATIC else 'on'
        env.update(IDAX_INCREMENTAL_DAX=mapping, IDAX_CAPTURE_HANDOFF='on' if name == IDAX else 'off')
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


HOST_BUILD = 'unpatched-host'
STANDARD_VMM = 'standard-kvm-vmm'
STANDARD_BUILD = 'standard-kvm'
RESTORE_BUILD = 'standard-kvm-restore'
COLD_BUILD = 'standard-kvm-cold'
COLD_MODES = ('file', 'near')
FAST_BUILD = 'standard-kvm-fast'
SEQUENTIAL_BUILD = 'standard-kvm-sequential'
SPARSE_BUILD = 'standard-kvm-sparse'
AHEAD_BUILD = 'standard-kvm-ahead'
REPORT_BUILD = 'standard-kvm-report'
COMBINED_BUILD = 'standard-kvm-combined'
INDEXED_BUILD = 'standard-kvm-indexed'
FIRSTREAD_BUILD = 'standard-kvm-firstread'
BULK_BUILD = 'standard-kvm-bulk'
READAHEAD_BUILD = 'standard-kvm-readahead'
STREAM_BUILD = 'standard-kvm-stream'
CLEAR_BUILD = 'standard-kvm-clear'
SHARED_READS_BUILD = 'standard-kvm-shared-reads'
NATIVE_RA_BUILD = 'standard-kvm-native-ra'
LIGHT_READ_BUILD = 'standard-kvm-light-read'
FREE_REPORT_BUILD = 'standard-kvm-free-report'
LIVE_REPORT_BUILD = 'standard-kvm-live-report'
BATCHED_REPORT_BUILD = 'standard-kvm-batched-report'
DAX_RA_BUILD = 'standard-kvm-dax-readahead'
DAX_SCAN_BUILD = 'standard-kvm-dax-scan'
# Immediate parent for each native readahead comparison. Both guest
# fixtures and independent C4 reports must use the same version chain.
TAIL_READ_PARENTS = {
    LIGHT_READ_BUILD: NATIVE_RA_BUILD,
    FREE_REPORT_BUILD: LIGHT_READ_BUILD,
    LIVE_REPORT_BUILD: FREE_REPORT_BUILD,
    BATCHED_REPORT_BUILD: LIVE_REPORT_BUILD,
}
SHARED_READ_BUILDS = (SHARED_READS_BUILD, NATIVE_RA_BUILD, *TAIL_READ_PARENTS, DAX_RA_BUILD, DAX_SCAN_BUILD)
# The default applies to new IDAX targets. Formal suites pass an explicit
# version and old target files never acquire new settings during replay.
DEFAULT_IDAX_BUILD = BATCHED_REPORT_BUILD
DEFAULT_IDAX = dict(optimization_build=DEFAULT_IDAX_BUILD, standard_prefault="ahead", host_source="off",
                    restore_order="longest", ram_lower="buffered", guest_expedited=True,
                    replay_vcpus=1, replay_guest_mib=4096)

DEMAND_BUILD = 'standard-kvm-demand'
READAROUND_BUILD = 'standard-kvm-readaround'
INDEXED_BUILDS = (INDEXED_BUILD, FIRSTREAD_BUILD, BULK_BUILD, READAHEAD_BUILD, STREAM_BUILD, CLEAR_BUILD, DEMAND_BUILD,
                  READAROUND_BUILD, *SHARED_READ_BUILDS)
# Each derivative locks its guest, advice and longest-first budget.
TUNING = {
    "local": ("local",),
    "keyboard": ("keyboard",),
    "publish": ("publish",),
    "base": ("keyboard", "base"),
    "window": ("window",),
    "tuned": ("local", "keyboard", "publish"),
    "lean": ("local", "keyboard", "publish", "lean"),
    "quick": ("local", "keyboard", "publish", "quick"),
    "swift": ("local", "keyboard", "publish", "lean", "quick"),
    "slim": ("local", "keyboard", "publish", "lean", "quick", "slim"),
    "handoff": ("local", "keyboard", "publish", "lean", "quick", "slim", "handoff"),
    "wake": ("local", "keyboard", "publish", "lean", "quick", "slim", "handoff", "wake"),
    "handoff-placement": ("local", "keyboard", "publish", "lean", "quick", "slim", "placement", "handoff"),
    "placement": ("local", "keyboard", "publish", "lean", "quick", "slim", "placement"),
    "holes": ("local", "keyboard", "publish", "lean", "quick", "holes"),
}
TUNING["indexed"] = (*TUNING["wake"], "indexed")
TUNING["firstread"] = (*TUNING["indexed"], "firstread")
TUNING["bulk"] = (*TUNING["firstread"], "bulk")
TUNING["readahead"] = (*TUNING["firstread"], "base")
TUNING["stream"] = (*TUNING["readahead"], "stream")
TUNING["clear"] = (*TUNING["stream"], "clear")
TUNING["shared-reads"] = (*TUNING["clear"], "shared_reads")
TUNING["native-ra"] = (*TUNING["shared-reads"], "native_ra")
TUNING["light-read"] = (*TUNING["native-ra"], "light_read")
TUNING["free-report"] = (*TUNING["light-read"], "free_report")
TUNING["live-report"] = (*TUNING["free-report"], "live_report")
TUNING["batched-report"] = (*TUNING["live-report"], "batched_report")
TUNING["dax-readahead"] = (*TUNING["shared-reads"], "dax_readahead")
TUNING["dax-scan"] = (*TUNING["dax-readahead"], "dax_scan")
TUNING["demand"] = (*TUNING["stream"], "demand")
TUNING["readaround"] = (*TUNING["stream"], "readaround")
TUNING_COMPONENTS = {"local": "aenv", "keyboard": "firecracker", "publish": "server",
                     "window": "kernel", "base": "firecracker", "lean": "kernel", "quick": "server",
                     "wake": "server", "slim": "kernel", "indexed": "kernel", "firstread": "kernel", "bulk": "kernel",
                     "stream": "kernel", "clear": "kernel", "demand": "kernel", "holes": "firecracker", "handoff": "firecracker",
                     "readaround": "firecracker", "placement": "idax-native", "shared_reads": "kernel",
                     "native_ra": "kernel", "light_read": "kernel", "free_report": "kernel", "live_report": "kernel",
                     "batched_report": "kernel", "dax_readahead": "kernel", "dax_scan": "kernel"}
DERIVATIVES = {"standard-kvm-" + name: features for name, features in TUNING.items()}
PUBLISH_BUILDS = tuple(k for k, v in DERIVATIVES.items() if "publish" in v)
COMBINED_BUILDS = (COMBINED_BUILD, *DERIVATIVES)
RAM_BUILDS = (SPARSE_BUILD, AHEAD_BUILD, REPORT_BUILD, *COMBINED_BUILDS)
# Read policy bits and whether a normalized snapshot may skip re-sorting.
FAST_MODES = {'lookup': ('1', False), 'stream': ('2', False), 'restore': ('0', True),
              'fastlookup': ('1', True), 'faststream': ('2', True), 'full': ('3', True)}
READ_MODES = {**FAST_MODES, 'ahead': ('1', True)}
STANDARD_BUILDS = (STANDARD_VMM, STANDARD_BUILD, RESTORE_BUILD, COLD_BUILD, FAST_BUILD, SEQUENTIAL_BUILD, *RAM_BUILDS)
STANDARD_GUEST = {'off': '0', 'read': '1', 'mmap': '2', 'both': '3', 'file': '3', 'near': '3'}
STANDARD_GUEST.update(dict.fromkeys(READ_MODES, '3'))
HOST_PARENT = 'ceba57acf8a5394f6e56077ef3985dcc4ea0dcda84a759743d4a1f60b7a972c5'
LATE_BUILD = 'late-block-binding'
VERSION_BUILD = 'version-reclamation'
VERSION_MODES = ('off', 'discard', 'defer', 'reuse')


def version_options(mode, *, trace, root):
    """Only on the version build. The base converter never runs a guest discard."""
    if mode not in VERSION_MODES or type(trace) is not bool:
        raise ValueError('unknown version reclamation policy')
    env = dict(IDAX_BLOCK_DISCARD='off' if mode == 'off' else 'on',
               IDAX_DISCARD_TRACE='on' if trace else 'off',
               IDAX_COMPACT_DEFER='on' if mode == 'defer' else 'off',
               IDAX_NATIVE_GC='on', IDAX_NATIVE_GC_BUDGET='64', IDAX_NATIVE_GC_INTERVAL_MS='1000')
    if mode == 'reuse':
        env['IDAX_COMPACT_REUSE_DIR'] = str(root / 'relocations')
    return env
