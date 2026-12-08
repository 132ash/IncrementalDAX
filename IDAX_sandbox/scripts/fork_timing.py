"""Optional CLOCK_MONOTONIC spans shared with AgentENV's Rust diagnostics."""
from contextlib import contextmanager
import json
import os
import time


@contextmanager
def span(work, event, **fields):
    output = os.environ.get('IDAX_FORK_TIMELINE')
    started = time.monotonic_ns()
    try:
        yield fields
    finally:
        ended = time.monotonic_ns()
        if output:
            row = dict(event=event, work=str(work), pid=os.getpid(),
                       start_ns=started, end_ns=ended, **fields)
            try:
                fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                try:
                    os.write(fd, (json.dumps(row, separators=(',', ':')) + '\n').encode())
                finally:
                    os.close(fd)
            except OSError:
                # Diagnostics must not invalidate a capture or change thaw.
                # Analysis separately requires complete stage coverage.
                pass
