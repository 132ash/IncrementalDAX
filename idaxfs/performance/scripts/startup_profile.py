"""Opt-in startup timing; restore every wrapped method before workload execution."""
from contextlib import contextmanager
from functools import wraps
import cProfile
import gc
import time
from pathlib import Path


class StartupProfile:
    def __init__(self, mode, output, label, cpu_path=None):
        self.mode, self.output, self.label = mode, output, label
        self.events, self.stack, self.originals = [], [], []
        self.cpu_profile = cProfile.Profile() if mode == 'cpu' else None
        self.epoch = time.perf_counter_ns()
        self.cpu_path = Path(cpu_path)/'cpu.stat' if cpu_path else None

    def group_cpu(self):
        return {k:int(v) for k,v in (line.split() for line in self.cpu_path.read_text().splitlines())
                if k in ('usage_usec','user_usec','system_usec')} if self.cpu_path else {}

    @contextmanager
    def span(self, name, details=None):
        row = dict(name=name, parent=self.stack[-1] if self.stack else None,
                   start_ns=time.perf_counter_ns()-self.epoch)
        index = len(self.events)
        self.events.append(row)
        self.stack.append(index)
        before = self.group_cpu()
        started, cpu = time.perf_counter_ns(), time.thread_time_ns()
        try:
            yield row
        finally:
            row.update(wall_ns=time.perf_counter_ns()-started,
                       controller_cpu_ns=time.thread_time_ns()-cpu)
            if before:
                row['cgroup_cpu_us'] = {k:v-before[k] for k,v in self.group_cpu().items()}
            if details:
                row.update(details)
            self.stack.pop()

    def wrap(self, owner, attribute, name, result_details=False):
        original = getattr(owner, attribute)

        @wraps(original)
        def measured(*args, **kwargs):
            key = name(*args, **kwargs) if callable(name) else name
            if self.mode == 'cpu' and key == 'guest.call:catalog-publish':
                kwargs['startup_profile'] = True
            with self.span(key) as row:
                result = original(*args, **kwargs)
            if result_details and isinstance(result, dict):
                if 'elapsed_ns' in result:
                    row['guest_work_ns'] = result['elapsed_ns']
                if isinstance(result.get('files'), int):
                    row['files'] = result['files']
                for field in ('build_ns', 'ioctl_ns', 'ioctls'):
                    if field in result:
                        row['guest_'+field] = result[field]
            return result

        self.originals.append((owner, attribute, original))
        setattr(owner, attribute, measured)

    def start(self, session_class):
        import native_e1
        import native_stages
        import startup_inputs
        from control_channel import Channel
        from native_catalog import NativeCatalog
        try:
            from compact_catalog import CompactRecords
        except ModuleNotFoundError:
            CompactRecords = None  # The frozen N0 catalog predates this format.

        self.wrap(startup_inputs, 'read_manifest', 'catalog.read_manifest')
        self.wrap(native_stages.Session, '__init__', 'session.create')
        self.wrap(native_e1.Native, '__init__', 'backend.native')
        self.wrap(native_e1.OverlayBD, '__init__', 'backend.overlaybd')
        self.wrap(native_e1.Guest, '__init__', 'guest.create')
        self.wrap(native_e1.vm_module, 'initrd', 'guest.initrd')
        self.wrap(native_e1.vm_module.VM, '__init__', 'guest.qemu_create')
        self.wrap(Channel, 'receive', lambda self, name, **kwargs: 'channel.receive:'+name)
        self.wrap(native_e1.vm_module.QMP, 'execute',
                  lambda self, command, *args, **kwargs: 'qmp:'+command)
        self.wrap(native_e1.Guest, 'call',
                  lambda self, operation, **kwargs: 'guest.call:'+operation,
                  result_details=True)
        self.wrap(native_e1.Guest,'call_binary',lambda self,operation,*args,**kwargs:'guest.binary:'+operation,result_details=True)
        try:
            from prepared_catalog import PreparedCatalog
        except ModuleNotFoundError:
            PreparedCatalog=None
        if PreparedCatalog is not None:
            self.wrap(PreparedCatalog,'__init__','catalog.load_prepared')
            self.wrap(PreparedCatalog,'validate','catalog.validate')
            self.wrap(PreparedCatalog,'associate','catalog.associate')
            self.wrap(PreparedCatalog,'bind','catalog.bind_prepared')
            self.wrap(NativeCatalog,'load_prepared','catalog.publish_prepared')
        self.wrap(session_class, 'initial_catalog', 'catalog.initial')
        self.wrap(NativeCatalog, 'publish', 'catalog.publish')
        self.wrap(NativeCatalog, 'resolve', 'catalog.resolve')
        if CompactRecords is not None:
            self.wrap(CompactRecords, 'freeze', 'catalog.compact')
        self.wrap(gc, 'collect', 'controller.gc')
        if self.cpu_profile:
            self.cpu_profile.enable()

    def close(self):
        if self.cpu_profile:
            self.cpu_profile.disable()
            self.cpu_profile.dump_stats(str(self.output/(self.label+'-startup.pstats')))
        for owner, attribute, original in reversed(self.originals):
            setattr(owner, attribute, original)
        self.originals.clear()

    def result(self, guest):
        # Inclusive spans are nested through parent IDs, so they must not be
        # summed across levels. Guest work is reported by the existing command.
        boot = guest.call('trajectory-lightweight',bench='lightweight',action='boot-log')
        boot_path = self.output/(self.label+'-boot.log')
        boot_path.write_text(boot.pop('dmesg'))
        return dict(mode=self.mode, events=self.events,
                    guest_creation=guest.creation_profile, boot=boot,
                    boot_log=boot_path.name,
                    control_channel=dict(guest.channel.metrics),
                    channel_wait_ns=guest.channel.wait_ns,
                    timing='inclusive wall and controller-thread CPU nanoseconds')
