"""Exercise consuming QMP range FDs on a live, paused VM."""
import fcntl
import os
from pathlib import Path
import struct
from native_memory import prefault,range_memfd,F_ADD_SEALS,SEAL_IMMUTABLE
from qmp import QMPError


def check(guest):
    qmp=guest.vm.qmp
    binding=next(r for r in qmp.execute('x-query-idax') if not r['pool'] and not r['writable'])
    row={k:binding[k] for k in ('index','generation','offset')};row['length']=4096
    data=struct.pack('<8sII4Q',b'IDAXPFT1',1,1,*(row[k] for k in ('index','generation','offset','length')))
    cases=[('unsealed',data,False),('short',data[:16],True),
           ('magic',b'INVALID!'+data[8:],True),('version',data[:8]+struct.pack('<I',2)+data[12:],True),
           ('count',data[:12]+struct.pack('<I',2)+data[16:],True),('trailing',data+b'X',True),
           ('generation',data[:24]+struct.pack('<Q',row['generation']+1)+data[32:],True),
           ('unaligned',data[:32]+struct.pack('<Q',row['offset']+1)+data[40:],True),
           ('overflow',data[:40]+struct.pack('<Q',(1<<64)-4096),True),
           ('over-limit',data+b'X'*(32768*32),True)]
    qmp.execute('stop')
    before=len(list(Path(f'/proc/{guest.vm.process.pid}/fd').iterdir()))
    try:
        source_only=getattr(guest,'lightweight_features',{}).get('handoff_source_only',False)
        attempts=[(False,case) for case in cases]
        if source_only:attempts.extend((True,case) for case in cases)
        for only,(name,payload,sealed) in attempts:
            fd=range_memfd('wire-check')
            try:
                os.write(fd,payload)
                if sealed:fcntl.fcntl(fd,F_ADD_SEALS,SEAL_IMMUTABLE)
                qmp.execute('getfd',dict(fdname='wire-check'),fd)
                try:qmp.execute('x-idax-prefault-data',dict(fdname='wire-check',**({'source-only':True} if only else {})))
                except QMPError:pass
                else:raise AssertionError('invalid payload accepted: '+name)
                try:qmp.execute('closefd',dict(fdname='wire-check'))
                except QMPError:pass
                else:raise AssertionError('consuming command leaked FD: '+name)
                assert qmp.execute('query-status')['status']=='paused'
            finally:os.close(fd)
        old=qmp.execute('x-idax-prefault',dict(ranges=[row]))
        new=prefault(guest,[row])
        assert (old['bytes'],old['ranges'])==(new['bytes'],new['ranges'])==(4096,1)
        if source_only:
            warmed=prefault(guest,[row],source_only=True)
            assert (warmed['bytes'],warmed['ranges'],warmed['calls'],warmed['kvm-ns'])==(4096,1,0,0)
            assert warmed['readahead-calls']==1 and warmed['readahead-bytes']==4096
        after=len(list(Path(f'/proc/{guest.vm.process.pid}/fd').iterdir()))
        assert before==after,(before,after)
        return dict(rejected=[r[0] for r in cases],fd_before=before,fd_after=after,
                    identical_coverage=True,paused_on_failure=True,source_only_checked=source_only)
    finally:qmp.execute('cont')
