"""Identical diagnostic wrappers for the frozen and candidate guest code."""
import time


def measure(module, root, request):
    fields={};originals=[]
    def wrap(name,field):
        original=getattr(module,name)
        def measured(*args,**kw):
            begin=time.perf_counter_ns()
            try:return original(*args,**kw)
            finally:
                fields[field+'_ns']=fields.get(field+'_ns',0)+time.perf_counter_ns()-begin
                fields[field+'_calls']=fields.get(field+'_calls',0)+1
        originals.append((name,original));setattr(module,name,measured)
    for name,field in [('changes','enumeration'),('open_inode','handle_open'),('layout','layout'),('dump_ranges','ranges'),('install','install')]:wrap(name,field)
    try:
        result=module.command(root,request)
        result['guest_segments']=fields
        return result
    finally:
        for name,original in originals:setattr(module,name,original)
