"""Identical ordinary/shared writes and fsync counts before and after cuts."""
CASES=[dict(kind=kind,mode=mode,sync=sync,file=f'write-{kind}-{mode}-{sync}',
    size=16<<10 if kind=='ordinary' else 4<<20)
    for kind in ('ordinary','shared') for mode in ('pwrite','mmap') for sync in ('batch','periodic')]


def write_case(session,generation,case):
    request=dict(bench='writes',**{k:case[k] for k in ('file','mode','sync')})
    # Establish private pages by the same real write on both policies.
    # File size no longer identifies private state when eligibility is zero.
    preparation=(session.call('trajectory-write-bench',**request,expected=81,values=[81])
                 if case['kind']=='ordinary' else None)
    first=session.call('trajectory-write-bench',**request,expected=81,values=[82,83])
    if session.system=='native':
        assert first['cache_before']['shared_pages']==(case['size']//4096 if case['kind']=='shared' else 0),first
    checkpoint=session.checkpoint([],generation)
    next_tool=session.call('trajectory-write-bench',**request,expected=83,values=[84])
    return dict(case=case,private_preparation=preparation,before=first,checkpoint=checkpoint,after=next_tool)


def diagnosed_case(session,generation,case,output,label):
    import json
    from block_io_probe import BlockIOProbe
    from lightweight_host_probe import HostProbe
    name=label+'-'+case['file'];host=block=None;guest_started=False;detail={}
    try:
        host=HostProbe([session],output,name,fault_waits=True,filter_threads=True,
            extra_roots=('vfs_fsync_range','ext4_sync_file','file_write_and_wait_range',
                         'jbd2_log_wait_commit','blkdev_issue_flush','submit_bio_wait'))
        block=BlockIOProbe(output,name)
        session.call('trajectory-lightweight',bench='lightweight',action='trace-functions',enabled=True)
        guest_started=True
        result=write_case(session,generation,case)
    finally:
        try:
            if guest_started:
                guest=session.call('trajectory-lightweight',bench='lightweight',action='trace-functions',enabled=False)
                path=output/(name+'-guest-trace.txt');path.write_text(guest.pop('trace'))
                detail['guest']=dict(guest,path=path.name)
        finally:
            try:
                if host:detail['host']=host.close()
            finally:
                if block:detail['block']=block.close()
                (output/(name+'-trace.json')).write_text(json.dumps(detail,indent=2)+'\n')
    return dict(result,diagnostic=detail)


def writes(session, *, diagnostic=False, output=None, label=None):
    return [(diagnosed_case(session,generation,case,output,label) if diagnostic
             else write_case(session,generation,case))
            for generation,case in enumerate(CASES,1)]
