"""Preparation scheduling at measured tool and checkpoint boundaries."""
import time


def configure(session,args):
    if getattr(args,'prepare_mode','off')=='off' or not session.catalog:return None
    from checkpoint_prepare import Preparation
    prep=Preparation(session.catalog.records,args.prepare_mode)
    session.catalog.preparation=prep
    prep.offer(dict(ino=i,generation=g) for i,g in sorted(session.catalog.trained_inodes))
    return prep


def before_tool(prep):
    if prep and prep.mode in ('runtime','combined'):prep.start()


def after_tool(prep,guest,args):
    started=time.perf_counter_ns()
    if prep:
        prep.record(guest)
        if prep.mode=='sync':prep.run_sync()
    idle=getattr(args,'idle_seconds',0)
    arrival=getattr(args,'early_arrival_ms',None)
    if arrival is not None:idle=min(idle,arrival/1000)
    if idle:
        if prep and prep.mode in ('idle','combined'):prep.start()
        time.sleep(idle)
        if prep:prep.pause()
    return dict(total_ns=time.perf_counter_ns()-started,explicit_idle_ns=int(idle*1e9),
                state=prep.report() if prep else None)
