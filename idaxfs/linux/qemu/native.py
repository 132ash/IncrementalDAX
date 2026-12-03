"""Native sealed-source bindings and checkpoint handoff (no content digests)."""
import array
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
import socket
import time


def sources(backend, offset, length):
    return source_request(backend, operation='sources', offset=offset, length=length)


def source_request(backend, **request):
    fds = []
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(60)
            sock.connect(str(backend.directory / 'control.sock'))
            sock.sendall((json.dumps(request) + '\n').encode())
            data, ancillary, flags, _ = sock.recvmsg(1 << 20, socket.CMSG_SPACE(253 * 4), socket.MSG_CMSG_CLOEXEC)
            for level, kind, payload in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    values = array.array('i')
                    values.frombytes(payload[:len(payload) // 4 * 4])
                    fds.extend(values)
            if flags & socket.MSG_CTRUNC:
                raise RuntimeError('truncated source descriptors')
            while not data.endswith(b'\n'):
                chunk = sock.recv(1 << 20)
                if not chunk:
                    raise EOFError('incomplete source reply')
                data += chunk
            result = json.loads(data)
            if 'error' in result:
                raise RuntimeError(result['error'])
            if len(fds) != len(result['sources']):
                raise RuntimeError('source descriptor count')
            for fd, source in zip(fds, result['sources']):
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != (source['device'], source['inode']):
                    raise RuntimeError('source identity changed')
            return result, fds
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise


def handoff_mapping(guest, requests, ranges):
    """Keep the application frozen until independent EPT and PTE work joins."""
    def prepare():
        start = time.perf_counter_ns()
        result = guest.vm.qmp.execute('x-idax-prefault', {'ranges': ranges})
        return result, time.perf_counter_ns() - start
    started = time.perf_counter_ns()
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(prepare)
        begin = time.perf_counter_ns()
        installed = guest.call('install-many', files=requests, handoff=True)
        install_ns = time.perf_counter_ns() - begin
        prepared, prefault_ns = pending.result()
    total = time.perf_counter_ns() - started
    return dict(files=installed,prepared=prepared,install_ns=install_ns,prefault_ns=prefault_ns,
        work_ns=total,overlap_ns=max(0,install_ns+prefault_ns-total))


class NativeBindings:
    def __init__(self, backend, guest):
        self.backend, self.guest = backend, guest
        self.manager = guest.vm.manager

    def coordinate(self, source, offset, length):
        for b in self.manager.bindings:
            if (b['device'], b['inode']) == (source['device'], source['inode']) and (
                    b['file-offset'] <= offset and offset + length <= b['file-offset'] + b['length']):
                return b['index'], b['generation'], b['offset'] + offset - b['file-offset']
        return None

    def bind_ranges(self, source, fd, runs):
        ranges = []
        for begin,end in sorted((r['file_offset'],r['file_offset']+r['length']) for r in runs):
            # The readonly descriptor authorizes this inode. Map its enclosing
            # complete file pages so a payload edge need not split a host PMD.
            # Guest entries and hot records still describe only requested data.
            if getattr(self.guest,'mapping_enabled',True) and 'bytes' in source:
                begin = begin // (2<<20) * (2<<20)
                end = min((end+(2<<20)-1)//(2<<20)*(2<<20),source['bytes']//4096*4096)
            if ranges and begin <= ranges[-1][1]:
                ranges[-1][1] = max(end,ranges[-1][1])
            else:
                ranges.append([begin,end])
        planned, pending = list(self.manager.bindings), []
        for begin,end in ranges:
            if self.coordinate(source,begin,end-begin):
                continue
            index, aperture = self.manager._allocate(end-begin,records=planned,alignment=2<<20,
                residue=begin % (2<<20) if getattr(self.guest,'mapping_enabled',True) else 0)
            generation = self.manager.generations.get(index,0)+1
            row = dict(index=index,generation=generation,offset=aperture,length=end-begin,
                **{'file-offset':begin})
            pending.append(row)
            planned.append(row)
        if not pending:
            return
        fcntl.flock(fd, fcntl.LOCK_SH)
        qmp = self.guest.vm.qmp
        qmp.execute('getfd', {'fdname': 'native-source'}, fd)
        try:
            qmp.execute('getfd', {'fdname': 'native-lease'}, fd)
        except BaseException:
            qmp.execute('closefd',{'fdname':'native-source'})
            raise
        acknowledged = qmp.execute('x-idax-bind-ranges', dict(layer=source['inode'],ranges=pending,
            **{'fdname':'native-source','lease-fdname':'native-lease'}))
        self.manager.bindings.extend(acknowledged)
        self.manager.generations.update({b['index']:b['generation'] for b in acknowledged})

    def install(self, names, *, handoff=False):
        start = time.perf_counter_ns()
        enabled = getattr(self.guest, 'mapping_enabled', True)
        layouts = self.guest.call('layouts', files=names, resident=handoff, legacy=not enabled)
        layout_ns = time.perf_counter_ns() - start
        resolve_ns = bind_ns = 0
        requests = []
        if layouts:
            self.manager._refresh()
        # Bind the union of this transaction's immutable source runs once.
        # Full task roots contain many files in the same sealed inode; binding
        # each file separately otherwise duplicates envelopes and descriptors.
        groups = {}
        file_extents = {}
        try:
            for name, layout in layouts.items():
                for extent in layout['extents']:
                    length = min(extent['length'], layout['bytes']-extent['logical'])//4096*4096
                    for chunk in range(0,length,256<<20):
                        start = time.perf_counter_ns()
                        result,fds = sources(self.backend,extent['physical']+chunk,min(256<<20,length-chunk))
                        resolve_ns += time.perf_counter_ns()-start
                        try:
                            for row in result['runs']:
                                if row['kind'] != 'immutable':
                                    continue
                                source = result['sources'][row['source']]
                                key = (source['device'],source['inode'])
                                if key not in groups:
                                    groups[key] = dict(source=source,fd=os.dup(fds[row['source']]),runs=[])
                                groups[key]['runs'].append(dict(row, file=name,
                                    logical=extent['logical']+row['logical']-extent['physical']))
                        finally:
                            for fd in fds:
                                os.close(fd)
            start = time.perf_counter_ns()
            for group in groups.values():
                self.bind_ranges(group['source'],group['fd'],group['runs'])
                for row in group['runs']:
                    index,generation,offset = self.coordinate(group['source'],row['file_offset'],row['length'])
                    file_extents.setdefault(row['file'],[]).append(dict(logical=row['logical'],offset=offset,
                        length=row['length'],binding=index,generation=generation))
            bind_ns += time.perf_counter_ns()-start
        finally:
            for group in groups.values():
                os.close(group['fd'])
        requests = [dict(file=name,extents=sorted(extents,key=lambda e:e['logical']))
                    for name,extents in file_extents.items()]
        start = time.perf_counter_ns()
        ranges = [dict(index=e['binding'], **{k:e[k] for k in ('generation','offset','length')})
            for request in requests for e in request['extents']]
        from native_memory import merge_ranges
        ranges = merge_ranges(ranges)
        if enabled and handoff and ranges:
            work = handoff_mapping(self.guest, requests, ranges)
        else:
            installed = self.guest.call('install-many', files=requests, handoff=handoff) if requests else {}
            work = dict(files=installed,prepared={},prefault_ns=0,install_ns=time.perf_counter_ns()-start,
                work_ns=time.perf_counter_ns()-start,overlap_ns=0)
        return dict(layout_ns=layout_ns, resolve_ns=resolve_ns, bind_ns=bind_ns,
            candidate_files=len(layouts),immutable_files=len(requests),
            immutable_bytes=sum(e['length'] for r in requests for e in r['extents']), **work)

    def reclaim(self):
        self.manager._refresh()
        retired = []
        for b in list(self.manager.bindings):
            if b['refs'] == 0:
                self.manager.unbind(b)
                retired.append(b['index'])
        return retired
