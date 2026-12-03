"""Bounded collection of files owned by one controller's native branches."""
from collections import deque
import fcntl
import json
import os
from pathlib import Path
import threading
import time


class BlockGC:
    def __init__(self):
        self.lock = threading.RLock()
        self.active = set()
        self.retained = set()
        self.owned = {}
        self.queue = deque()
        self.roots = {}
        self.configs = {}
        self.guest_roots = {}

    def register(self, config):
        with self.lock:self.active.add(Path(config).resolve())

    def close(self, config):
        with self.lock:
            config=Path(config).resolve()
            self.active.discard(config)
            self.guest_roots.pop(config,None)

    def retain_guest(self, config, root):
        with self.lock:self.guest_roots[Path(config).resolve()]=Path(root).resolve()

    def _root_resources(self, path):
        if path not in self.roots:
            root=json.loads(path.read_text())
            self.roots[path]=tuple(Path(r['path']).resolve() for kind in ('sources','nodes')
                                   for r in root[kind] if r is not None)
        return self.roots[path]

    def _own(self, path):
        path = Path(path).resolve()
        if path not in self.owned and path.is_file():
            st = path.stat()
            self.owned[path] = st.st_dev, st.st_ino
            self.queue.append(path)

    def published(self, config, snapshot, previous):
        with self.lock:
            config, snapshot = Path(config).resolve(), Path(snapshot).resolve()
            self.retained.add(snapshot)
            value = json.loads(config.read_text())
            root = Path(value['nativeIndex'])
            # Only this image's own newly published resources become deletion
            # candidates. Parent and offline source paths remain external.
            for path in (root, root.with_suffix('.nodes'), previous['data'], previous['index']):
                if path and Path(path).resolve().parent == config.parent:self._own(path)

    def release(self, snapshot):
        with self.lock:
            snapshot = Path(snapshot).resolve()
            if snapshot not in self.retained:raise ValueError('snapshot is not retained')
            self.retained.remove(snapshot)
            self._own(snapshot)

    def _reachable(self):
        owners = set(self.active) | self.retained
        live = set(owners)
        for config in owners:
            cached = self.configs.get(config)
            # Retained cuts are immutable. Only active image configurations
            # can acquire a new durable root between collections.
            if cached is not None and config not in self.active:
                live.update(cached[1]);continue
            st = config.stat();identity = st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns
            if cached is not None and cached[0] == identity:
                live.update(cached[1]);continue
            value = json.loads(config.read_text())
            resources = {Path(path).resolve() for path in
                (value.get('upper',{}).get('data'),value.get('upper',{}).get('index')) if path}
            root_path = value.get('nativeIndex')
            if root_path:
                path = Path(root_path).resolve();resources.add(path)
                resources.update(self._root_resources(path))
            self.configs[config] = identity,resources
            live.update(resources)
        for config in tuple(self.configs):
            if config not in owners:del self.configs[config]
        for path in self.guest_roots.values():
            live.add(path);live.update(self._root_resources(path))
        for path in tuple(self.roots):
            if path not in live:del self.roots[path]
        return live

    def collect(self, budget=64):
        if not 1 <= budget <= 4096:raise ValueError('collection budget')
        started = time.perf_counter_ns()
        removed = [];busy = examined = 0;directories = set()
        with self.lock:
            live = self._reachable()
            for _ in range(min(budget,len(self.queue))):
                path = self.queue.popleft();examined += 1
                if path in live:
                    self.queue.append(path);continue
                try:fd = os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW)
                except FileNotFoundError:
                    del self.owned[path];continue
                try:
                    st = os.fstat(fd)
                    if (st.st_dev,st.st_ino) != self.owned[path]:
                        raise ValueError('collection candidate identity changed: '+str(path))
                    try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:
                        busy += 1;self.queue.append(path);continue
                    path.unlink();directories.add(path.parent)
                    removed.append(dict(path=str(path),bytes=st.st_size))
                    del self.owned[path]
                finally:os.close(fd)
            for path in directories:
                fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
                try:os.fsync(fd)
                finally:os.close(fd)
            pending = sum(p not in live for p in self.queue)
        return dict(examined=examined,removed=removed,busy=busy,pending=pending,
            owned_files=len(self.owned),retained_roots=len(self.retained),
            elapsed_ns=time.perf_counter_ns()-started)


POOL = BlockGC()
