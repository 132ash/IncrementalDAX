"""Bounded host-only preparation of writable upper ranges before publication.

These mappings never enter the QEMU aperture. Final binding still requires the
sealed file, its lease, the final receipt set and an actual VMM acknowledgement.
"""
import ctypes
import heapq
import mmap
import os
import select
import threading
import time

from bindings import require

LIBC = ctypes.CDLL(None, use_errno=True)
LIBC.mmap.restype = ctypes.c_void_p
LIBC.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
LIBC.mlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
LIBC.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]


class StagedUpper:
    def __init__(self, service, budget=8 << 20, *, strict=False, prepare=None):
        require(isinstance(budget, int) and budget >= 0, 'invalid upper warmup budget')
        self.service, self.budget, self.strict = service, budget, strict
        self.ranges = {}
        self.locked_bytes = 0
        self.identity = None
        self.latest = {}
        self.offset_owners = {}
        self.warm_offsets = set()
        self.cold_heap, self.warm_heap = [], []
        self.warm_version, self.mapped_version = 0, -1
        self.cursor = None
        self.layout_cursor = None
        self.layout_members = {}
        self.layout_chunks = {}
        self.write_sequence = 0
        self.prepare = prepare
        self.prepared = None
        self.prepared_identity = None
        self.error = None
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.wake = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        self.metrics = dict(polls=0, prepared_bytes=0, peak_locked_bytes=0, cpu_seconds=0,
                            next_upper_ms=0, index_prepare_ms=0, receipt_pages=0, payload_bytes=0,
                            warmed_bytes=0, unwarmed_bytes=0, warmup_failures=0,
                            full_polls=0, incremental_polls=0, received_receipts=0,
                            cursor_resets=0, layout_polls=0, received_chunks=0,
                            handoff_calls=0, handoff_pages=0, handoff_ms=0,
                            handoff_cpu_seconds=0)
        self.metrics['event_wakes'] = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _reset(self, identity):
        self._release()
        self.latest.clear()
        self.layout_members.clear()
        self.layout_chunks.clear()
        self.offset_owners.clear()
        self.warm_offsets.clear()
        self.cold_heap.clear()
        self.warm_heap.clear()
        self.warm_version += 1
        self.mapped_version = -1
        self.identity = identity
        self.prepared_identity = None

    def _select_warm(self):
        """Maintain the lowest budget/PAGE offsets with bounded lazy heaps."""
        limit = self.budget // 4096
        if not limit:
            return
        def cold_top():
            while self.cold_heap and (self.cold_heap[0] not in self.offset_owners or
                                      self.cold_heap[0] in self.warm_offsets):
                heapq.heappop(self.cold_heap)
            return self.cold_heap[0] if self.cold_heap else None
        def warm_top():
            while self.warm_heap and -self.warm_heap[0] not in self.warm_offsets:
                heapq.heappop(self.warm_heap)
            return -self.warm_heap[0] if self.warm_heap else None
        while cold_top() is not None:
            candidate = cold_top()
            if len(self.warm_offsets) >= limit:
                largest = warm_top()
                if candidate >= largest:
                    break
                heapq.heappop(self.warm_heap)
                self.warm_offsets.remove(largest)
                heapq.heappush(self.cold_heap, largest)
            heapq.heappop(self.cold_heap)
            self.warm_offsets.add(candidate)
            heapq.heappush(self.warm_heap, -candidate)
            self.warm_version += 1
        # DATA/ZERO reallocations cannot accumulate an epoch-long tombstone log.
        if len(self.cold_heap) > 2 * len(self.offset_owners) + 2 * limit + 64:
            self.cold_heap = [o for o in self.offset_owners if o not in self.warm_offsets]
            heapq.heapify(self.cold_heap)
        if len(self.warm_heap) > 2 * limit + 64:
            self.warm_heap = [-o for o in self.warm_offsets]
            heapq.heapify(self.warm_heap)

    def _refresh_ranges(self, fd, force=False):
        if not force and self.mapped_version == self.warm_version:
            return
        runs = []
        for offset in sorted(self.warm_offsets):
            if runs and sum(runs[-1]) == offset:
                runs[-1][1] += 4096
            else:
                runs.append([offset, 4096])
        wanted = {tuple(run) for run in runs}
        for key in set(self.ranges) - wanted:
            LIBC.munmap(self.ranges.pop(key), key[1])
            self.locked_bytes -= key[1]
        for offset, length in sorted(wanted - set(self.ranges)):
            address = LIBC.mmap(None, length, mmap.PROT_READ, mmap.MAP_SHARED, fd, offset)
            if address == ctypes.c_void_p(-1).value:
                self.metrics['warmup_failures'] += 1
                if self.strict:
                    raise OSError(ctypes.get_errno(), 'stage mmap')
                continue
            if LIBC.mlock(address, length):
                error = ctypes.get_errno()
                LIBC.munmap(address, length)
                self.metrics['warmup_failures'] += 1
                if self.strict:
                    raise OSError(error, 'stage mlock budget')
                continue
            self.ranges[offset, length] = address
            self.locked_bytes += length
            self.metrics['prepared_bytes'] += length
            self.metrics['peak_locked_bytes'] = max(self.metrics['peak_locked_bytes'], self.locked_bytes)
        self.mapped_version = self.warm_version

    def _apply(self, status, *, reset=False, full=False):
        identity = status['identity']
        if reset or self.identity != identity:
            self._reset(identity)
        pages = status['pages']
        if pages and self.prepared_identity != identity:
            started = time.perf_counter_ns()
            self.service.call('prepare', epoch=identity['epoch'] + 1)
            self.metrics['next_upper_ms'] += (time.perf_counter_ns() - started) / 1e6
            self.prepared_identity = identity
        updates, changed_offsets = {}, {}
        for page in pages:
            require(page['identity'] == identity, 'receipt belongs to another upper')
            logical = page['logical']
            require(isinstance(logical, int) and logical >= 0 and logical % 4096 == 0,
                    'invalid logical receipt')
            require(logical not in updates, 'duplicate logical receipt')
            old = self.latest.get(logical)
            require(old is None or page['sequence'] >= old['sequence'], 'late receipt')
            require(old is None or page['sequence'] != old['sequence'] or page == old, 'conflicting receipt replay')
            updates[logical] = dict(page, identity=self.identity)
            offset = page['offset']
            if offset is not None:
                require(offset >= 4096 and offset % 4096 == 0, 'invalid payload location')
                require(offset not in changed_offsets, 'overlapping page allocations')
                changed_offsets[offset] = logical
        for offset, logical in changed_offsets.items():
            owner = self.offset_owners.get(offset)
            require(owner is None or owner == logical or
                    (owner in updates and updates[owner]['offset'] != offset),
                    'overlapping page allocations')
        # Empty incremental polls do not open the upper or traverse any receipts.
        fd = os.open(status['path'], os.O_RDONLY) if pages or full else None
        try:
            if fd is not None:
                metadata = os.fstat(fd)
                require((metadata.st_dev, metadata.st_ino) == (identity['device'], identity['inode']), 'upper identity changed')
                require(all(offset + 4096 <= metadata.st_size for offset in changed_offsets),
                        'payload location exceeds upper file')
            layout_changed = False
            for logical, page in updates.items():
                old = self.latest.get(logical)
                if old and old['offset'] is not None and old['offset'] != page['offset']:
                    offset = old['offset']
                    del self.offset_owners[offset]
                    if offset in self.warm_offsets:
                        self.warm_offsets.remove(offset)
                        self.warm_version += 1
                    layout_changed = True
            for logical, page in updates.items():
                old = self.latest.get(logical)
                offset = page['offset']
                if offset is not None and (old is None or old['offset'] != offset):
                    self.offset_owners[offset] = logical
                    if self.budget >= 4096:
                        heapq.heappush(self.cold_heap, offset)
                    layout_changed = True
                self.latest[logical] = page
            payload_bytes = len(self.offset_owners) * 4096
            if self.strict:
                require(payload_bytes <= self.budget, 'upper warmup budget exhausted before seal')
            if layout_changed:
                self._select_warm()
            if fd is not None:
                self._refresh_ranges(fd, force=full)
            self.metrics.update(receipt_pages=len(self.latest), payload_bytes=payload_bytes,
                                warmed_bytes=self.locked_bytes,
                                unwarmed_bytes=payload_bytes - self.locked_bytes)
        finally:
            if fd is not None:
                os.close(fd)
        self.metrics['polls'] += 1
        self.metrics['received_receipts'] += len(pages)

    def _update(self, status):
        """Legacy/full status, also the authoritative final complete-set check."""
        cursor = status.get('cursor')
        restart = cursor is not None and self.cursor is not None and cursor['session'] != self.cursor['session']
        self._apply(status, reset=restart, full=True)
        self.cursor = cursor
        self.layout_cursor = status.get('layout_cursor')
        self.write_sequence = status['sequence']
        if self.layout_cursor is not None:
            self.layout_members.clear()
            for page in status['pages']:
                chunk, member = divmod(page['logical'] // 4096, 64)
                self.layout_members[chunk * 64 * 4096] = self.layout_members.get(chunk * 64 * 4096, 0) | (1 << member)
        self.metrics['full_polls'] += 1

    def _poll_layout(self, *, compact_directory=True):
        status = self.service.call('layout_changes', cursor=self.layout_cursor,
            compact_directory=compact_directory and not self.stop.is_set())
        cursor, reset = status['layout_cursor'], status['reset']
        revision, sequence = status['layout_revision'], status['sequence']
        require(isinstance(reset, bool) and cursor['identity'] == status['identity'] and
                cursor['revision'] == revision and status['chunk_pages'] == 64,
                'invalid layout cursor response')
        require(reset or (cursor['identity'] == self.layout_cursor['identity'] and
                          cursor['session'] == self.layout_cursor['session'] and
                          revision >= self.layout_cursor['revision'] and
                          sequence >= self.write_sequence), 'layout cursor moved backwards')
        start = 0 if reset else self.layout_cursor['revision']
        require(status['from_revision'] == start, 'layout response skipped cursor')
        pages, members, previous = [], {}, (start, -1)
        for chunk in status['chunks']:
            logical, version, mask = chunk['logical'], chunk['revision'], chunk['members']
            require(isinstance(logical, int) and logical >= 0 and logical % (64 * 4096) == 0 and
                    logical not in members and start < version <= revision and
                    previous < (version, logical), 'invalid layout chunk revision')
            require(isinstance(mask, int) and 0 < mask < (1 << 64), 'invalid chunk membership')
            old_mask = 0 if reset else self.layout_members.get(logical, 0)
            require(mask & old_mask == old_mask, 'layout lost registered members')
            seen, end = 0, 0
            for run in chunk['runs']:
                first, count, offset = run['first'], run['pages'], run['offset']
                require(isinstance(first, int) and isinstance(count, int) and
                        first >= end and count > 0 and first + count <= 64,
                        'invalid layout run')
                require(offset is None or (isinstance(offset, int) and offset >= 4096 and offset % 4096 == 0),
                        'invalid payload location')
                seen |= ((1 << count) - 1) << first
                end = first + count
                for page in range(first, end):
                    address = logical + page * 4096
                    require(address + 4096 <= status['length'], 'layout exceeds device')
                    physical = None if offset is None else offset + (page - first) * 4096
                    old = None if reset else self.latest.get(address)
                    if old is not None and old['offset'] == physical:
                        continue
                    # Older uppers may still contain ZERO overrides; their first
                    # write registers a physical slot. DATA slots stay stable.
                    require(old is None or old['offset'] is None, 'stable layout slot changed')
                    pages.append(dict(identity=status['identity'], logical=address, offset=physical,
                                      sequence=sequence,
                                      allocation_generation=1 if old is None else old.get('allocation_generation', 1) + 1))
            require(seen == mask, 'layout runs differ from membership')
            members[logical] = mask
            previous = (version, logical)
        require(previous[0] == revision, 'incomplete layout revision stream')
        self._apply(dict(status, pages=pages), reset=reset)
        self.layout_members.update(members)
        self.layout_chunks.update((chunk['logical'], chunk) for chunk in status['chunks'])
        require(len(self.latest) == status['receipt_pages'] and
                len(self.layout_members) == status['layout_chunks'], 'incomplete incremental layout set')
        if self.prepare and (members or reset):
            started = time.perf_counter_ns()
            self.prepared = self.prepare(status)
            self.metrics["index_prepare_ms"] += (time.perf_counter_ns() - started) / 1e6
        if self.prepared:
            status['prepared'] = self.prepared
        self.layout_cursor = cursor
        self.write_sequence = sequence
        self.metrics['layout_polls'] += 1
        self.metrics['received_chunks'] += len(members)
        self.metrics['cursor_resets'] += int(reset)
        return status

    def _poll(self, *, compact_directory=True):
        if self.prepare is None:
            self.prepare = getattr(self.service, 'prepare_layout', None)
            if self.prepare is not None:
                self.layout_cursor = None  # Bootstrap the worker with the full layout once.
        if self.layout_cursor is not None or self.prepare:
            return self._poll_layout(compact_directory=compact_directory)
        # A full bootstrap also negotiates old services without receipt cursors.
        if self.cursor is None:
            status = self.service.call('status')
            self._update(status)
            return status
        status = self.service.call('receipt_changes', cursor=self.cursor)
        cursor = status['cursor']
        reset = status['reset']
        require(isinstance(reset, bool) and cursor['identity'] == status['identity'] and
                cursor['sequence'] == status['sequence'], 'invalid receipt cursor response')
        require(reset or (cursor['identity'] == self.cursor['identity'] and
                          cursor['session'] == self.cursor['session'] and
                          cursor['sequence'] >= self.cursor['sequence']), 'receipt cursor moved backwards')
        require(all(p['sequence'] <= cursor['sequence'] for p in status['pages']),
                'receipt exceeds response sequence')
        self._apply(status, reset=reset)
        require(len(self.latest) == status['receipt_pages'], 'incomplete incremental receipt set')
        self.cursor = cursor
        self.metrics['incremental_polls'] += 1
        self.metrics['cursor_resets'] += int(reset)
        return status

    def _run(self):
        if hasattr(self.service, 'directory') and os.environ.get('IDAX_STAGE_POLLING') != '1':
            self._run_events()
            return
        while not self.stop.wait(.05):
            started = time.thread_time()
            with self.lock:
                try:
                    self._poll()
                except Exception as error:
                    self.error = error
                    break
                finally:
                    self.metrics['cpu_seconds'] += time.thread_time() - started

    def _run_events(self):
        # A separate libc object keeps the mmap test double independent.
        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        notify = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        path, watch = None, -1
        last_poll = 0.0
        try:
            if notify < 0:
                raise OSError(ctypes.get_errno(), 'inotify_init1')
            if libc.inotify_add_watch(notify, os.fsencode(self.service.directory), 0x100 | 0x80) < 0:
                raise OSError(ctypes.get_errno(), 'watch epoch directory')
            while not self.stop.is_set():
                started = time.thread_time()
                with self.lock:
                    status = self._poll()
                    last_poll = time.monotonic()
                    self.metrics['cpu_seconds'] += time.thread_time()-started
                if status['path'] != path:
                    if watch >= 0:
                        libc.inotify_rm_watch(notify, watch)
                    path = status['path']
                    watch = libc.inotify_add_watch(notify, os.fsencode(path), 0x2 | 0x4 | 0x400 | 0x800)
                    if watch < 0:
                        raise OSError(ctypes.get_errno(), 'watch upper payload')
                    # Close the interval between the first poll and installing
                    # the watch; subsequent writes remain queued as events.
                    continue
                if self.stop.is_set():
                    break
                ready, _, _ = select.select([notify, self.wake], [], [])
                if self.wake in ready:
                    break
                # Coalesce a busy writer's notifications to the existing 50 ms
                # preparation cadence. Idle files stay asleep indefinitely.
                delay = max(0, last_poll + .05 - time.monotonic())
                if delay and select.select([self.wake], [], [], delay)[0]:
                    break
                try:
                    os.read(notify, 65536)
                except BlockingIOError:
                    pass
                self.metrics['event_wakes'] += 1
        except Exception as error:
            with self.lock:
                self.error = error
        finally:
            if notify >= 0:
                os.close(notify)

    def _stop(self):
        self.stop.set()
        if self.wake is not None:
            try:
                os.eventfd_write(self.wake, 1)
            except BlockingIOError:
                pass

    def prepare_handoff(self, controller, generation, previous=None):
        """Prepare a coherent live prefix while writers and polling continue.

        The cached latest chunk revisions provide the handoff consumer's delta.
        Keeping this lock through export prevents the candidate root advancing
        between its descriptor and range list. Writable data may still change;
        finalize and seal later check the complete layout and final data fence.
        """
        started, cpu = time.perf_counter_ns(), time.thread_time()
        with self.lock:
            require(not self.stop.is_set(), 'staging worker already finalized')
            if self.error:
                raise self.error
            # Whole-directory maintenance belongs to the background poll.
            # A foreground handoff only consumes its coherent layout prefix.
            status = self._poll(compact_directory=False)
            require(self.layout_cursor is not None, 'live handoff needs layout cursors')
            revision = previous['revision'] if previous else 0
            changes = dict(reset=False, layout_revision=status['layout_revision'],
                chunks=sorted((chunk for chunk in self.layout_chunks.values()
                               if chunk['revision'] > revision),
                              key=lambda chunk: (chunk['revision'], chunk['logical'])))
            handoff = controller.prepare_handoff(status, generation, previous, changes=changes)
            self.metrics['handoff_calls'] += 1
            self.metrics['handoff_pages'] += sum(row[2] // 4096 for row in handoff['ranges'])
            self.metrics['handoff_ms'] += (time.perf_counter_ns() - started) / 1e6
            self.metrics['handoff_cpu_seconds'] += time.thread_time() - cpu
            return handoff

    def finalize(self, *, compact=False):
        self._stop()
        self.thread.join(timeout=65)
        require(not self.thread.is_alive(), 'staging worker did not drain')
        with self.lock:
            return self._final_status(compact=compact)

    def _final_status(self, *, compact):
        if self.error:
            raise self.error
        if self.cursor is not None or self.layout_cursor is not None or self.prepare or getattr(self.service, 'prepare_layout', None):
            # Stop writers before this final cursor exchange. Sequence, epoch,
            # session and complete-set count are checked by _poll; begin also
            # compares all logical keys with the guest and seal checks the
            # final sequence atomically. Only the remaining delta crosses RPC.
            try:
                status = self._poll()
            except ValueError as error:
                raise ValueError('incomplete final receipt set: ' + str(error)) from error
            return status if compact else dict(status, pages=[self.latest[k] for k in sorted(self.latest)])
        status = self.service.call('status')
        self._update(status)
        require(self.latest == {p['logical']: p for p in status['pages']}, 'incomplete final receipt set')
        return status

    def _release(self):
        for (_, length), address in self.ranges.items():
            LIBC.munmap(address, length)
        self.ranges.clear()
        self.locked_bytes = 0

    def close(self):
        self._stop()
        self.thread.join(timeout=65)
        require(not self.thread.is_alive(), 'staging worker is still active')
        if self.wake is not None:
            os.close(self.wake)
            self.wake = None
        with self.lock:
            self._release()
