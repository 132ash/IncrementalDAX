"""Opt-in L1 function graph for block-device startup during a restore group."""
from pathlib import Path
import os
import re
import time


class BackendStartupProbe:
    ROOTS=('ublk_ctrl_add_dev','ublk_ctrl_start_dev','io_uring_setup',
           'blk_mq_alloc_disk','add_disk_fwnode','synchronize_rcu_expedited')

    def __init__(self,output,label):
        self.output=Path(output)/(label+'-backend-startup-trace.txt')
        tracing=Path('/sys/kernel/debug/tracing')
        available={line.split()[0] for line in (tracing/'available_filter_functions').read_text().splitlines()}
        self.functions=[name for name in self.ROOTS if name in available]
        if not self.functions:raise RuntimeError('backend startup trace functions unavailable')
        name='idax-backend-'+str(os.getpid())+'-'+str(time.monotonic_ns())
        self.instance=tracing/'instances'/name
        self.instance.mkdir()
        try:
            for name,value in [('tracing_on','0'),('buffer_size_kb','1024'),
                               ('set_ftrace_filter','\n'.join(self.functions)),
                               ('current_tracer','function_graph'),('options/funcgraph-tail','1'),
                               ('tracing_on','1')]:
                (self.instance/name).write_text(value)
        except BaseException:
            self.close()
            raise

    def close(self):
        instance=self.instance
        if not instance.exists():return
        (instance/'tracing_on').write_text('0')
        content=(instance/'trace').read_text()
        self.output.write_text(content)
        (instance/'current_tracer').write_text('nop')
        instance.rmdir()
        return dict(path=self.output.name,functions=self.functions,bytes=len(content),
                    lost_events=bool(re.search(r'LOST \d+ EVENTS',content)))
