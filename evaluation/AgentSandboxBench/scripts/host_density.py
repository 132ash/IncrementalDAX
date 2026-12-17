"""Memory limit and cgroup counters for each application run."""
from pathlib import Path


class MemoryCap:
    """A reversible wall on one explicitly owned, non-root cgroup."""
    def __init__(self,group,gib,*,disable_swap=False,cgroup_root=Path('/sys/fs/cgroup')):
        from backend_profiles import memory_cap_bytes
        self.group=Path(group).resolve();root=Path(cgroup_root).resolve()
        if self.group==root or not self.group.is_relative_to(root) or not self.group.is_dir():
            raise ValueError('memory cap requires an existing non-root experiment cgroup')
        self.bytes=memory_cap_bytes(gib);self.disable_swap=disable_swap;self.lease=None

    def events(self):
        return {k:int(v) for k,v in (r.split() for r in (self.group/'memory.events').read_text().splitlines())}

    def counters(self):
        values={}
        for name in ('memory.pressure','memory.stat'):
            path=self.group/name
            if not path.exists():
                continue
            for line in path.read_text().splitlines():
                key,*fields=line.split()
                if key in ('some','full'):
                    values[key+'_us']=int(dict(item.split('=') for item in fields)['total'])
                if key in ('pgscan','pgsteal','workingset_refault_file'):
                    values[key]=int(fields[0])
        return values

    def counter_deltas(self):
        return {k:v-self.initial[k] for k,v in self.counters().items() if k in self.initial}

    def __enter__(self):
        from backend_profiles import parameter_lease
        self.initial=self.counters()
        self.before=self.events();settings={self.group/'memory.max':self.bytes}
        if self.disable_swap:settings[self.group/'memory.swap.max']=0
        self.lease=parameter_lease(settings);self.lease.__enter__();return self

    def events_delta(self):
        value=self.events();delta={k:v-self.before.get(k,0) for k,v in value.items()}
        if any(v<0 for v in delta.values()):raise ValueError('memory.events reset')
        return delta

    def __exit__(self,*args):
        if self.lease:return self.lease.__exit__(*args)
