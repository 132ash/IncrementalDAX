"""Independent block I/O trace for the application diagnostic interval."""
import os
from pathlib import Path
import re
import time


class BlockIOProbe:
    def __init__(self, output, label):
        self.output=Path(output)/(label+'-block-io-trace.txt')
        self.path=Path('/sys/kernel/debug/tracing/instances')/(
            'idax-block-'+str(os.getpid())+'-'+str(time.monotonic_ns()))
        self.path.mkdir()
        try:
            for name,value in [('tracing_on','0'),('trace_clock','mono'),
                               ('buffer_size_kb','1024'),
                               ('events/block/block_rq_issue/enable','1'),
                               ('events/block/block_rq_complete/enable','1'),
                               ('tracing_on','1')]:
                (self.path/name).write_text(value)
        except BaseException:
            self.close()
            raise

    def close(self):
        if not self.path.exists():return None
        (self.path/'tracing_on').write_text('0')
        content=(self.path/'trace').read_text()
        self.output.write_text(content)
        overrun=sum(int(n) for path in (self.path/'per_cpu').glob('cpu*/stats')
                    for n in re.findall(r'^overrun:\s*(\d+)',path.read_text(),re.M))
        self.path.rmdir()
        return dict(path=self.output.name,bytes=len(content),overrun=overrun)
