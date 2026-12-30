"""One sampling graph per host and service, with a shared pause for all decisions."""
import asyncio
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import fcntl
import json
import os
from pathlib import Path
import random
import time

from evaluation.workloads.runner.events import check

HTTP_CONCURRENCY = 4
TRANSPORT = {"ConnectionError", "ProxyError", "Timeout", "TimeoutError", "ConnectTimeout", "ReadTimeout"}
# The privileged sampler owns the lease. Its model worker may run as a
# different user. No credential fingerprint is needed in the lock path.
STATE = Path("/run/incrementaldax-epcc")
CODEX_STATE = Path("/run/incrementaldax-codex")


@contextmanager
def sampling_lease(directory=STATE):
    """Reject a competing graph before starting its VMs. Do not queue a second batch on failure."""
    provider = "Codex CLI" if directory.name == CODEX_STATE.name else "EPCC"
    directory.mkdir(mode=0o700, exist_ok=True)
    check(directory.resolve() == directory and directory.stat().st_uid == os.geteuid()
          and not directory.stat().st_mode & 0o077, f"unsafe {provider} state directory")
    with (directory / "lease").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"another {provider} graph owns the host request queue") from None
        yield directory / "window.json"


def transient_failure(row):
    """Only these recorded failures justify a transport retry, including for a probe."""
    return (row["status"] is None and row["error"] in TRANSPORT
            or row["status"] == 429 and row["error"] == "rate_limit"
            or row["status"] in (500, 502, 503, 504) and row["error"] == "http_error")


def retry_delay(headers, attempt):
    """Retry-After can be an HTTP date or a delay in whole seconds."""
    value = headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdigit():
        return max(1, int(value) * 10**9)
    try:
        target = parsedate_to_datetime(value)
        if target.tzinfo is not None:
            return max(1, int(target.timestamp() * 1e9) - time.time_ns())
    except (TypeError, ValueError, OverflowError):
        pass
    return int((2 ** (attempt - 1) + random.uniform(0, 1)) * 1e9)


class RequestQueue:
    """All updates run on the lease holder's event loop, including across retries."""
    def __init__(self, path):
        self.path = path
        state = json.loads(path.read_bytes()) if path.exists() else {}
        self.resume_ns = state.get("resume_ns", 0)
        self.stopped = asyncio.Event()
        self.active = self.peak = 0

    @property
    def halted(self):
        return self.stopped.is_set()

    def pause(self, until):
        # Overlapping failures can extend a pause, never shorten it. Preserve
        # the deadline across a process restart, including a fifth rejection.
        self.resume_ns = max(until, self.resume_ns)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(dict(resume_ns=self.resume_ns)))
        temp.replace(self.path)

    async def admit(self):
        while not self.halted:
            now = time.time_ns()
            if self.resume_ns <= now:
                check(self.active < HTTP_CONCURRENCY, "sampling concurrency exceeded")
                return now
            try:
                await asyncio.wait_for(self.stopped.wait(), (self.resume_ns - now) / 1e9)
            except asyncio.TimeoutError:
                pass
