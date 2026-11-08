"""Publish a sealed pool independently of its asynchronous durable root."""
import json
import os
from pathlib import Path
import time
import uuid

from bindings import require
from checkpoint import durable, durable_many
from runtime_table import RuntimeTable


def page_runs(pages):
    ranges = []
    for page in pages:
        if ranges and ranges[-1][0]+ranges[-1][1] == page:
            ranges[-1][1] += 4096
        else:
            ranges.append([page,4096])
    return ranges


def read_memory_root(path):
    record = json.loads(Path(path).read_text())
    if 'description' in record:
        record = json.loads(Path(record['description']).read_text())
    table = record.get('table', record)
    if 'base' not in table:
        return table
    result = RuntimeTable(read_memory_root(table['base']))
    result.apply(table['delta'])
    return result.export()


class MemoryCheckpoint:
    def __init__(self, directory, service, catalog, storage_tool):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.service = service
        self.catalog = str(Path(catalog).resolve())
        self.storage_tool = str(Path(storage_tool).resolve())
        self.prepared = None

    def prepare(self, base):
        start = time.perf_counter_ns()
        current = self.service.call('memory_identity')
        next_upper = self.service.call('prepare', epoch=current['identity']['epoch'] + 1)
        next_upper_ms = (time.perf_counter_ns() - start) / 1e6
        preload = self.service.call('memory_preload', catalog=self.catalog, base=base)
        self.prepared = current
        return dict(preload=preload, next_upper=next_upper, next_upper_ms=next_upper_ms,
                    total_ms=(time.perf_counter_ns() - start) / 1e6)

    @staticmethod
    def stage_frame(binding, pages, revision=1, existing=()):
        ranges = []
        for logical in pages:
            if logical in existing: continue
            if ranges and ranges[-1][0] + ranges[-1][2] == logical:
                ranges[-1][2] += 4096
            else:
                ranges.append([logical, binding['offset'] + logical, 4096,
                               binding['index'], binding['generation'], logical])
        return dict(ranges=ranges, pages=len(pages), revision=revision, layer=binding['layer'])

    def publish(self, generation, base, pool, binding, pages, dirty, table, *, hold=None, fault=None,
                compact=False, membership_revision=0):
        require(pool.sealed, 'memory publication requires a sealed pool')
        metadata = pool.path.stat()
        require((binding['device'], binding['inode'], binding['length'], binding['layer']) ==
                (metadata.st_dev, metadata.st_ino, pool.length, pool.layer), 'memory binding changed pool identity')
        path = self.directory / f'memory-{generation}.json'
        root_path = self.directory / f'root-{generation}.json'
        if path.exists():
            record = json.loads(path.read_text())
            require(record['generation'] == generation and record['pool_inode'] == metadata.st_ino
                    and record['pool_device'] == metadata.st_dev,
                    'memory replay changed pool identity')
            require(record['base'] == base and record['pages'] == (pages if compact else page_runs(pages))
                    and record['dirty'] == (dirty if compact else page_runs(dirty))
                    and record.get('membership_revision', 0) == membership_revision
                    and record.get('table', table) == table and record.get('binding', binding) == binding,
                    'memory replay changed description')
        else:
            require(self.prepared is not None, 'prepare the next upper before publishing memory')
            status = self.prepared
            request_id = uuid.uuid4().hex
            # This independent hard link keeps P alive after Pool/VM/controller exit.
            retained = Path('/dev/shm') / f'idax-memory-{request_id}'
            os.link(pool.path, retained)
            metadata = retained.stat()
            record = dict(request_id=request_id, generation=generation, epoch=status['identity']['epoch'],
                length=pool.length, pool=str(retained), pool_device=metadata.st_dev, pool_inode=metadata.st_ino,
                pages=pages if compact else page_runs(pages), dirty=dirty if compact else page_runs(dirty),
                membership_revision=membership_revision, table=table, binding=binding,
                catalog=self.catalog, base=base, name=f'memory-{generation}',
                storage_tool=self.storage_tool, output=str(self.directory / f'durable-{generation}.json'),
                requested_ns=time.time_ns(), hold=str(hold) if hold else None, fault=fault)
            root = dict(request_id=request_id, generation=generation, pool=record['pool'],
                        membership_revision=membership_revision, description=str(path))
            durable_many([(path, record), (root_path, root)])
        if not root_path.exists():
            require('table' in record, 'memory description missing table')
            durable(root_path, dict(request_id=record['request_id'], generation=generation,
                pool=record['pool'], membership_revision=record['membership_revision'], description=str(path)))
        cut = self.service.call('memory_cut', task=str(path))
        self.prepared = None
        ack = dict(request_id=record['request_id'], generation=generation, mode='memory',
                   memory_ns=time.time_ns(), requested_ns=record['requested_ns'], cut=cut)
        ack_path = self.directory / f'memory-ack-{generation}.json'
        if ack_path.exists():
            ack = json.loads(ack_path.read_text())
        else:
            durable(ack_path, ack)
        return ack

    def wait_durable(self, request_id, timeout=120):
        deadline = time.monotonic() + timeout
        while True:
            state = self.service.call('memory_status')
            require(state.get('request_id', request_id) == request_id, 'stale memory task')
            if state['state'] == 'durable':
                return state
            if state['state'] == 'failed':
                raise RuntimeError(state['error'])
            if time.monotonic() >= deadline:
                raise TimeoutError('memory persistence task timed out')
            time.sleep(.01)
