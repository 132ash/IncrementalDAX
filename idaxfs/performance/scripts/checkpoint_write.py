"""Identical ordinary/shared writes and fsync counts before and after cuts."""
CASES=[dict(kind=kind,mode=mode,sync=sync,file=f'write-{kind}-{mode}-{sync}',
    size=16<<10 if kind=='ordinary' else 4<<20)
    for kind in ('ordinary','shared') for mode in ('pwrite','mmap') for sync in ('batch','periodic')]


def writes(session):
    result=[]
    for generation,case in enumerate(CASES,1):
        request=dict(bench='writes',**{k:case[k] for k in ('file','mode','sync')})
        first=session.call('trajectory-write-bench',**request,expected=81,values=[82,83])
        if session.system=='native':
            assert first['cache_before']['shared_pages']==(case['size']//4096 if case['kind']=='shared' else 0),first
        checkpoint=session.checkpoint([],generation)
        next_tool=session.call('trajectory-write-bench',**request,expected=83,values=[84])
        result.append(dict(case=case,before=first,checkpoint=checkpoint,after=next_tool))
    return result
