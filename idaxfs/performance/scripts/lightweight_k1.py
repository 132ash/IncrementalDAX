"""K1: fixed live ranges after different access histories."""
import time


def run(session,diagnostic=False):
    def guest(action,**kw):
        return session.call('trajectory-lightweight',bench='lightweight',action=action,**kw)
    result=dict(input_files=10000,input_bytes=10000*4096)
    cases=[]
    for generation,(history,pending) in enumerate(((1000,100),(10000,100),(10000,1000)),2):
        row=dict(history=history,pending=pending)
        row['visit']=guest('visit',history=history,pending=pending,byte=80+generation)
        row['repeat']=guest('repeat')
        if diagnostic:row['before']=guest('census')
        started=time.perf_counter_ns()
        if diagnostic:
            session.call('profile',enabled=True,handoff_trace=True)
            session.guest.catalog_diagnostic=True
        try:
            with session.catalog.frozen():
                row['checkpoint']=session.checkpoint([],generation,fanout=True,hold_frozen=True)
                begin=time.perf_counter_ns();hot=session.catalog.hot()
                row['hot_ns']=time.perf_counter_ns()-begin
                row['hot']=dict(ranges=len(hot),bytes=sum(e['length'] for e in hot),
                                metrics=session.catalog.last_hot_metrics)
        finally:
            session.call('thaw-if-frozen')
            if diagnostic:
                row['function_profile']=session.call('profile',enabled=False)
                session.guest.catalog_diagnostic=False
        row['complete_ns']=time.perf_counter_ns()-started
        row['verify']=guest('verify',pending=pending,byte=80+generation)
        if diagnostic:row['after']=guest('census')
        cases.append(row)
    result['cases']=cases
    result['close']=guest('close')
    return result
