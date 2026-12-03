"""One VM, disjoint cold mmap/read/sparse inputs and a hot-body remap."""
import time
from native_stages import cold_fixture
from prepare import cached_bytes


def combined_reads(session,packed,system):
    def cold():
        if system=='native':
            session.guest.vm.qmp.execute('x-idax-drop-mappings')
            if session.guest.lightweight_features.get('retained_hints'):
                session.guest.vm.qmp.execute('x-idax-reset-hints')
        return cold_fixture(packed)
    result=dict(order=['shared:mmap','shared:remap','chain:read','sparse:1024-pages'],
                independent_files=True)
    result['mmap_cold_reset']=cold()
    started=time.perf_counter_ns()
    opened=session.call('mapping-open',file='shared',aliases=1,verify_cold=True)
    first=session.call('mapping-scan',file='shared')
    first['with_open_wall_ns']=time.perf_counter_ns()-started
    first['cold_check_ns']=opened['cold']['elapsed_ns']
    first['with_open_ns']=first['with_open_wall_ns']-first['cold_check_ns']
    result.update(mmap_open=opened,mmap_cold=first,mmap_hot=session.call('mapping-scan',file='shared'))
    session.call('mapping-close',file='shared')
    result['remap_body_resident_bytes']=cached_bytes(packed/'base.data')
    session.call('mapping-open',file='shared',aliases=1)
    result['remap']=session.call('mapping-scan',file='shared')
    result['mmap_verified']=session.call('mapping-verify',file='shared')
    session.call('mapping-close',file='shared')
    result['read_cold_reset']=cold()
    result['read_cold']=session.call('read',file='chain',verify_cold=True)
    result['read_verified']=session.call('verify',file='chain')
    result['sparse_cold_reset']=cold()
    result['sparse_open']=session.call('mapping-open',file='sparse',aliases=1,verify_cold=True)
    indices=[(37+n*40503)%65536 for n in range(1024)]
    result['sparse_cold']=session.call('mapping-scan',file='sparse',pages=indices)
    result['sparse_hot']=session.call('mapping-scan',file='sparse',pages=indices)
    result['sparse_body_resident_bytes']=cached_bytes(packed/'base.data')
    result['sparse_verified']=session.call('mapping-verify',file='sparse')
    session.call('mapping-close',file='sparse')
    return result


def validate_inputs(layouts):
    names=('shared','chain','sparse')
    rows={r['file']:r for r in layouts if r['file'] in names}
    if set(rows)!=set(names):raise ValueError('missing combined read input')
    if len({r['ino'] for r in rows.values()})!=3:raise ValueError('combined read inputs alias an inode')
    ranges=sorted((e['physical'],e['physical']+e['length'],name)
        for name,row in rows.items() for e in row['extents'])
    for left,right in zip(ranges,ranges[1:]):
        if left[1]>right[0]:raise ValueError('combined read physical ranges overlap')
    return dict(disjoint_physical_ranges=True,inputs=[dict(file=name,ino=r['ino'],size=r['size'],extents=r['extents']) for name,r in rows.items()])
