"""Bounded per-VM publication queue, separate from shared byte preparation.

A caller submits immutable source receipts and delivers the returned control
message to the guest. Only its acknowledgement marks the logical page ready.
"""
from dataclasses import dataclass
from bindings import BindingManager, require


@dataclass
class Request:
    logical: int
    view_generation: int
    token: int
    source_key: str
    canceled: bool = False
    bytes_ready: bool = False
    address_ready: bool = False
    installed: bool = False
    message: dict | None = None


class PublicationQueue:
    def __init__(self, qmp, catalog, length, limit=32):
        require(limit > 0, 'invalid publication capacity')
        self.qmp, self.catalog, self.length, self.limit = qmp, catalog, length, limit
        self.requests = {}

    def enqueue(self, key, logical, generation, token, source_key):
        require(key not in self.requests and len(self.requests) < self.limit, 'publication queue full or duplicate')
        require(isinstance(source_key, str) and source_key, 'missing source identity')
        self.requests[key] = Request(logical, generation, token, source_key)

    def cancel(self, key):
        request = self.requests[key]
        require(not request.address_ready, 'cancel bound request through guest acknowledgement')
        request.canceled = True

    def bind(self, key, receipt, current_generation):
        request = self.requests[key]
        require(not request.canceled and request.view_generation == current_generation == receipt['generation'],
                'stale or canceled preparation')
        require(receipt['source_key'] == request.source_key, 'preparation source mismatch')
        request.bytes_ready = True
        extent = {k: receipt[k] for k in ('page', 'path', 'file_offset', 'device', 'inode', 'length')}
        extent['logical'] = request.logical
        manifest = {'version': 1, 'delta': True, 'generation': current_generation,
                    'catalog': str(self.catalog), 'length': self.length, 'extents': [extent]}
        manager = BindingManager(self.qmp)
        table = manager.publish(manifest)  # actual QMP bind/query acknowledgement
        request.address_ready = True
        request.message = dict(table['extents'][0], token=request.token, view_generation=current_generation)
        return request.message

    def acknowledge(self, key, installed):
        request = self.requests[key]
        require(request.address_ready, 'address was not bound')
        request.installed = installed
        # The caller may share this binding with another view on the same VM.
        # Only guest reference release + x-idax-unbind can retire its address.

    def retire(self, key):
        return self.requests.pop(key)
