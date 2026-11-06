"""Publish a sealed pool independently of its asynchronous durable root."""
import json
import os
from pathlib import Path
import time
import uuid

from bindings import require
from checkpoint import durable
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

    def publish(self, generation, base, pool, binding, pages, dirty, table, *, hold=None, fault=None):
        require(pool.sealed, 'memory publication requires a sealed pool')
        path = self.directory / f'memory-{generation}.json'
        if path.exists():
            record = json.loads(path.read_text())
            require(record['generation'] == generation and record['pool_inode'] == pool.path.stat().st_ino,
                    'memory replay changed pool identity')
        else:
            status = self.service.call('memory_identity')
            request_id = uuid.uuid4().hex
            # This independent hard link keeps P alive after Pool/VM/controller exit.
            retained = Path('/dev/shm') / f'idax-memory-{request_id}'
            os.link(pool.path, retained)
            metadata = retained.stat()
            record = dict(request_id=request_id, generation=generation, epoch=status['identity']['epoch'],
                length=pool.length, pool=str(retained), pool_device=metadata.st_dev, pool_inode=metadata.st_ino,
                pages=page_runs(pages), dirty=page_runs(dirty), catalog=self.catalog, base=base, name=f'memory-{generation}',
                storage_tool=self.storage_tool, output=str(self.directory / f'durable-{generation}.json'),
                requested_ns=time.time_ns(), hold=str(hold) if hold else None, fault=fault)
            durable(path, record)
            durable(self.directory / f'root-{generation}.json', dict(request_id=request_id,
                generation=generation, pool=record['pool'], binding=binding, table=table))
        self.service.call('memory_cut', task=str(path))
        ack = dict(request_id=record['request_id'], generation=generation, mode='memory',
                   memory_ns=time.time_ns(), requested_ns=record['requested_ns'])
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
