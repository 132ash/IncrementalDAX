"""Capture and attest actual KVM RAM slots in an owned VMM cgroup subtree.

Only successful registrations, guest System RAM, a guest marker and stable host
identity establish the mapping. This module has no workload or fixture runner.
"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

PAGE = 4096


def dump(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def kernfs_id_offset():
    """Read the running kernel's BTF rather than pinning a historical offset."""
    types = json.loads(subprocess.check_output([
        'bpftool', '-j', 'btf', 'dump', 'file', '/sys/kernel/btf/vmlinux',
        'format', 'raw'], timeout=25))['types']
    by_id = {row['id']: row for row in types}
    def member(row):
        for item in row.get('members', []):
            if item['bits_offset'] % 8:
                continue
            if item['name'] == 'id':
                return item['bits_offset'] // 8
            child = by_id.get(item['type_id'], {})
            if item['name'] == '(anon)' and child.get('kind') in ('STRUCT', 'UNION'):
                offset = member(child)
                if offset is not None:
                    return item['bits_offset'] // 8 + offset
        return None
    node = next(row for row in types if row.get('kind') == 'STRUCT' and row.get('name') == 'kernfs_node')
    offset = member(node)
    if offset is None:
        raise ValueError('running kernel BTF has no byte-aligned kernfs_node.id')
    return offset


def parse_maps(raw):
    regions = []
    for line in raw.splitlines():
        fields = line.split(maxsplit=5)
        start, end = (int(x, 16) for x in fields[0].split('-'))
        major, minor = (int(x, 16) for x in fields[3].split(':'))
        regions.append(dict(start=start, end=end, offset=int(fields[2], 16),
                            device=os.makedev(major, minor), inode=int(fields[4]),
                            permissions=fields[1]))
    return regions

def ram_address(pfn, slots):
    address = pfn * PAGE
    matches = [s['host'] + address - s['guest'] for s in slots
               if s['guest'] <= address < s['guest'] + s['size']]
    if len(matches) != 1:
        raise RuntimeError(f'guest PFN {pfn} has {len(matches)} RAM slots')
    return matches[0]

def validate_slots(slots):
    if not slots:
        raise RuntimeError('missing actual KVM RAM layout')
    for slot in slots:
        if slot['guest'] < 0 or slot['host'] < 0 or slot['size'] <= 0 or any(slot[k] % PAGE for k in ('guest', 'host', 'size')):
            raise RuntimeError('unaligned/empty RAM slot')
    ordered = sorted(slots, key=lambda s: s['guest'])
    for left, right in zip(ordered, ordered[1:]):
        if left['guest'] + left['size'] > right['guest']:
            raise RuntimeError('overlapping RAM slots')

def identity(vm, proc_root, cgroup_root):
    proc = proc_root / str(vm['pid'])
    ticks = int((proc / 'stat').read_text().rsplit(')', 1)[1].split()[19])
    if ticks != vm['start_time_ticks']:
        raise RuntimeError('process start time changed')
    if Path(os.readlink(proc / 'exe')).resolve() != Path(vm['executable']).resolve():
        raise RuntimeError('process executable mismatch')
    group = vm['cgroup']
    if not group.startswith('/') or '..' in Path(group).parts:
        raise RuntimeError('invalid cgroup')
    if (proc / 'cgroup').read_text().splitlines() != ['0::' + group]:
        raise RuntimeError('process cgroup mismatch')
    if str(vm['pid']) not in (cgroup_root / group.lstrip('/') / 'cgroup.procs').read_text().split():
        raise RuntimeError('PID absent from owned cgroup')
    if vm.get('api_socket') and vm['api_socket'].encode() not in (proc / 'cmdline').read_bytes().split(b'\0'):
        raise RuntimeError('sandbox API socket mismatch')
    return proc

def ram_ranges(iomem):
    ranges=[((int(a,16)+PAGE-1)//PAGE,(int(b,16)+1)//PAGE)
            for a,b in re.findall(r'^\s*([0-9a-f]+)-([0-9a-f]+) : System RAM$',iomem,re.M)]
    assert ranges and all(a<b for a,b in ranges),'missing guest RAM ranges'
    assert all(b<=c for (_,b),(c,_) in zip(sorted(ranges),sorted(ranges)[1:]))
    return sorted(ranges)

def slots_for_ram(lines,pid,iomem):
    latest={}
    for line in lines.splitlines():
        row=line.split('\t')
        if len(row)!=6 or not row[0].isdigit() or int(row[0])!=pid:continue
        assert int(row[5])==0 and int(row[3],16)>0,'failed or removed KVM RAM slot'
        latest[int(row[1])]=dict(guest=int(row[2],16),size=int(row[3],16),host=int(row[4],16))
    ranges=ram_ranges(iomem)
    chosen=[slot for slot in latest.values() if any(slot['guest']<b*PAGE and slot['guest']+slot['size']>a*PAGE for a,b in ranges)]
    validate_slots(chosen)
    assert all(any(slot['guest']<=a*PAGE and b*PAGE<=slot['guest']+slot['size'] for slot in chosen) for a,b in ranges)
    return chosen

def bind_vm(directory,pids,cgroup,exe,sid,*,proc_root=Path('/proc'),cgroup_root=Path('/sys/fs/cgroup')):
    iomem=(directory/'iomem.txt').read_text();marker=json.loads((directory/'marker.json').read_text())
    assert marker['sandbox_id']==sid
    found=[]
    captured=(directory/'kvm-slots.tsv').read_text()
    registered={int(row[0]) for line in captured.splitlines() if len(row:=line.split('\t'))==6 and row[0].isdigit()}
    for pid in pids:
        if pid not in registered:continue
        proc=proc_root/str(pid)
        vm=dict(pid=pid,start_time_ticks=int((proc/'stat').read_text().rsplit(')',1)[1].split()[19]),
                executable=exe,cgroup=cgroup,sandbox_id=sid)
        identity(vm,proc_root,cgroup_root)
        slots=slots_for_ram(captured,pid,iomem)
        with (proc/'mem').open('rb',buffering=0) as stream:
            actual=os.pread(stream.fileno(),len(marker['text']),ram_address(marker['pfn'],slots))
        if actual==marker['text'].encode():found.append((vm,slots))
    assert len(found)==1,'guest marker must identify one owned cold VMM'
    vm,slots=found[0];dump(directory/'vmm-identity.json',vm)
    proof=dict(status='PASS',slots=slots,iomem=iomem,marker_verified=True,
               scope='successful RAM registration selected against actual guest iomem, marker and process identity')
    dump(directory/'ram-attestation.json',proof)
    return vm,proof

def ram_capture_program(group_id, *, ancestor_level=None, kernfs_id_offset=None, clock_ticks=100):
    """Exact legacy group, or an explicitly owned subtree including future children."""
    predicate = 'cgroup == '+str(group_id)+' && args->cmd == 0x4020ae46'
    begin = end = birth = emit = clear = ''
    if ancestor_level is not None:
        assert ancestor_level > 0 and isinstance(kernfs_id_offset, int) and kernfs_id_offset >= 0
        assert clock_ticks > 0
        predicate = 'args->cmd == 0x4020ae46'
        # bpftrace 0.20 cannot resolve this kernel's kernfs_node.id directly.
        # Its byte offset is obtained from running-kernel BTF, never hardcoded.
        begin = ('$cg=curtask->cgroups->dfl_cgrp; if ($cg->level >= '+str(ancestor_level)+') { '
                 '$ancestor=$cg->ancestors['+str(ancestor_level)+']; '
                 'if (*(uint64 *)((uint64)$ancestor->kn+'+str(kernfs_id_offset)+') == '+str(group_id)+') {')
        end = '} }'
        birth = '@birth[tid]=curtask->start_boottime*'+str(clock_ticks)+'/1000000000; @group[tid]=cgroup;'
        emit = 'printf("IDENTITY\\t%d\\t%llu\\t%llu\\n",pid,@group[tid],@birth[tid]);'
        clear = 'delete(@birth[tid]);delete(@group[tid]);'
    return '''struct region { unsigned int slot; unsigned int flags; unsigned long guest; unsigned long size; unsigned long host; };
BEGIN { printf("READY\\n"); }
tracepoint:syscalls:sys_enter_ioctl /PREDICATE/ {
 SCOPE_BEGIN
 $r=(struct region *)uptr(args->arg); @active[tid]=1; @slot[tid]=$r->slot; @guest[tid]=$r->guest; @size[tid]=$r->size; @host[tid]=$r->host;
 BIRTH
 SCOPE_END
}
tracepoint:syscalls:sys_exit_ioctl /@active[tid]/ {
 IDENTITY
 printf("%d\\t%lu\\t%lx\\t%lx\\t%lx\\t%ld\\n",pid,@slot[tid],@guest[tid],@size[tid],@host[tid],args->ret);
 delete(@active[tid]);delete(@slot[tid]);delete(@guest[tid]);delete(@size[tid]);delete(@host[tid]);
 CLEAR
}
interval:s:240 { exit(); }
END { clear(@active);clear(@slot);clear(@guest);clear(@size);clear(@host); END_CLEAR }
'''.replace('PREDICATE', predicate).replace('SCOPE_BEGIN', begin).replace('SCOPE_END', end).replace(
        'BIRTH', birth).replace('IDENTITY\n', emit+'\n').replace('END_CLEAR',
        'clear(@birth);clear(@group);' if ancestor_level is not None else '').replace('CLEAR\n', clear+'\n')

class RamCapture:

    def __init__(self, out, container, cli, *, directory=None, proc_root=Path('/proc'), cgroup_root=Path('/sys/fs/cgroup')):
        self.out, self.cli = (out, cli)
        self.directory = directory if directory is not None else out / 'physical-cache'
        self.directory.mkdir()
        self.tracer = None
        self.proc_root, self.cgroup_root = (proc_root, cgroup_root)
        info = json.loads(subprocess.check_output(['docker', 'inspect', container], timeout=15))[0]
        assert info['Config']['Labels']['agentenv.experiment'] == 'isolated-storage-check'
        assert info['Config']['Labels']['agentsandboxbench.run_id'] == out.parents[2].name
        self.cgroup = (self.proc_root / str(info['State']['Pid']) / 'cgroup').read_text().strip().split('::')[1]
        self.cgpath = self.cgroup_root / self.cgroup.lstrip('/')
        self.child_scope = info['Config']['Labels'].get('asb.vmm-child-cgroup') == 'on'
        if not self.child_scope:
            raise ValueError('RAM capture requires an attested VMM child cgroup')
        options = {}
        from host_sandbox_monitor import Binding
        self.binding = Binding(container, out, proc_root=self.proc_root, cgroup_root=self.cgroup_root)
        self.cgpath = self.binding.cgroup
        import re
        assert re.fullmatch('asbvmm[a-z0-9]+\\.slice', self.cgpath.name)
        assert '..' not in self.cgpath.parts and self.cgpath.parent == self.cgroup_root
        assert self.binding.private_service_cgroup == self.cgroup_root / self.cgroup.lstrip('/')
        assert self.binding.private_service_cgroup.parent == self.cgpath
        self.cgroup = self.binding.cgroup_path
        self.birth_directory = self.proc_root / str(info['State']['Pid']) / 'root/workspace/env/logs/vmm-cgroups'
        options = dict(ancestor_level=len(Path(self.cgroup).parts) - 1, kernfs_id_offset=kernfs_id_offset(), clock_ticks=os.sysconf('SC_CLK_TCK'))
        self.capture_group_id = self.cgpath.stat().st_ino
        program = ram_capture_program(self.capture_group_id, **options)
        dump(self.directory / 'capture-scope.json', dict(mode='explicit_experiment_subtree', parent=self.cgroup, parent_id=self.capture_group_id, service_pid=info['State']['Pid'], started_before_vmm_creation_required=True, **options))
        (self.directory / 'capture.bt').write_text(program)
        with (self.directory / 'kvm-slots.tsv').open('x') as stdout, (self.directory / 'capture.stderr').open('x') as stderr:
            self.tracer = subprocess.Popen(['bpftrace', '-q', '-B', 'line', str(self.directory / 'capture.bt')], stdout=stdout, stderr=stderr, env=dict(os.environ, BPFTRACE_PERF_RB_PAGES='8'))
        try:
            deadline = time.monotonic() + 20
            while 'READY' not in (self.directory / 'kvm-slots.tsv').read_text():
                if self.tracer.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('owned KVM RAM-slot capture did not become ready')
                time.sleep(0.1)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.tracer and self.tracer.poll() is None:
            self.tracer.send_signal(signal.SIGINT)
            try:
                self.tracer.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.tracer.kill()
                self.tracer.wait(timeout=5)

    def ready(self):
        self.close()
        assert self.tracer.returncode == 0
        import re
        assert not re.search('lost\\s+[1-9]|ERROR', (self.directory / 'capture.stderr').read_text(), re.I)
        assert self.cgpath.stat().st_ino == self.capture_group_id, 'capture parent was replaced'

    def bind(self, directory, sid):
        bound = self.binding.resolve(sid)
        pid = bound['pid']
        proc = self.proc_root / str(pid)
        lines = (proc / 'cgroup').read_text().splitlines()
        assert len(lines) == 1 and lines[0].startswith('0::/'), 'VMM membership unavailable'
        group = self.cgroup_root / lines[0][3:].lstrip('/')
        assert group.parent == self.cgpath and group.name.startswith('vmm-'), 'VMM is outside declared children'
        assert set(map(int, (group / 'cgroup.procs').read_text().split())) == {pid}, 'VMM child membership changed'
        birth = json.loads((self.birth_directory / (group.name + '.json')).read_text())
        ns_pid = int(next((l for l in (proc / 'status').read_text().splitlines() if l.startswith('NSpid:'))).split()[-1])
        assert birth['creation'] == 'clone3_CLONE_INTO_CGROUP' and birth['birth_cgroup'] == lines[0]
        assert birth['namespace_pid'] == ns_pid, 'birth PID mismatch'
        records = [line.split('\t') for line in (directory / 'kvm-slots.tsv').read_text().splitlines()]
        captured = {(int(r[2]), int(r[3])) for r in records if len(r) == 4 and r[0] == 'IDENTITY' and (int(r[1]) == pid)}
        expected = (group.stat().st_ino, int(bound['start_ticks']))
        assert captured == {expected}, 'missing or stale KVM registration identity'
        vm, proof = bind_vm(directory, [pid], lines[0][3:], os.readlink(proc / 'exe'), sid, proc_root=self.proc_root, cgroup_root=self.cgroup_root)
        assert vm['start_time_ticks'] == int(bound['start_ticks']), 'VMM start time changed after binding'
        identity(vm, self.proc_root, self.cgroup_root)
        dump(directory / 'vmm-child-binding.json', dict(status='PASS', vmm_binding=bound, cgroup_birth=birth, capture_parent=self.cgroup, actual_cgroup=vm['cgroup'], registration_identity=dict(cgroup_id=expected[0], start_ticks=expected[1])))
        return (vm, proof)
