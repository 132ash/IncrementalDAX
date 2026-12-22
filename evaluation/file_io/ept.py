"""Count VMX EPT violations for the fixture, not the guest tool's code and RAM."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
from uuid import uuid4

from evaluation.workloads.runner.events import check
from .account import pages
from .guest import P


def coordinates(state, samples):
    result = set()
    for _, (dev, ino, offset), (index, generation, pos) in samples:
        b = state["bindings"][index]
        check(b and (b["index"], b["generation"], b["device"], b["inode"]) == (index, generation, dev, ino)
              and pos - b["offset"] == offset and 0 <= offset <= b["length"] - P,
              "unverified EPT coordinate")
        result.add(state["aperture"] + pos)
    check(len(result) == len(samples) == 1024, "aliased EPT coordinates")
    return result


def summarize(text, target):
    entries, written = map(int, re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)", text).groups())
    faults = [int(a, 16) & -P for a in re.findall(r"kvm_page_fault: .*? address 0x([0-9a-f]+) ", text)]
    check(len(faults) == entries == written, "incomplete KVM trace")
    hits = [a for a in faults if a in target]
    return dict(ept=len(hits), ept_pages=len(set(hits)), out_of_file=entries - len(hits),
                missed=written - entries)


def policy_times():
    """Read scheduler policy residency for the current CPU set without requesting a frequency."""
    result = {}
    for cpu in os.sched_getaffinity(0):
        path = Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/stats/time_in_state")
        try:
            result[cpu] = {int(f): int(t) for f, t in (line.split() for line in path.read_text().splitlines())}
        except OSError:
            continue
    return result


def fault_cpus(text, target, before, after):
    """Only report a policy range for CPUs that actually serviced target faults."""
    pairs = re.findall(r"\[(\d+)\].*?kvm_page_fault: .*? address 0x([0-9a-f]+) ", text)
    cpus = {int(cpu) for cpu, a in pairs if int(a, 16) & -P in target}
    result = dict(ept_cpus=len(cpus))
    if not cpus or not cpus <= before.keys() & after.keys():
        return result
    seen = {freq for cpu in cpus for freq, ticks in after[cpu].items()
            if ticks > before[cpu].get(freq, ticks)}
    if seen:
        result.update(policy_min_khz=min(seen), policy_max_khz=max(seen))
    return result


@contextmanager
def violations(p, runs, cap, *, observe_policy=False):
    from page_chain_audit import control
    vm = p.b.session.binding.resolve(p.sid)
    pid = vm["pid"]
    check(p.b.session.binding.owned(pid) and
          Path("/sys/module/kvm_intel/parameters/ept").read_text().strip() == "Y", "require owned Intel EPT VM")
    proc = Path("/proc", str(pid))
    state = control(proc / "cwd/idax.sock", {"op": "query"})["state"]
    target = coordinates(state, pages(runs, cap["bindings"]))
    threads = {t.name for t in (proc / "task").iterdir()}
    root = Path("/sys/kernel/tracing/instances") / ("h0-ept-" + uuid4().hex)
    event = root / "events/kvm/kvm_page_fault"
    counts = {}
    root.mkdir()
    try:
        (root / "tracing_on").write_text("0")
        (root / "buffer_size_kb").write_text("512")
        (root / "set_event_pid").write_text(" ".join(sorted(threads)))
        (root / "options/event-fork").write_text("1")
        (event / "filter").write_text(
            f"fault_address >= {min(target)} && fault_address < {max(target) + P}")
        (event / "enable").write_text("1")
        before = policy_times() if observe_policy else {}
        (root / "tracing_on").write_text("1")
        yield counts
        (root / "tracing_on").write_text("0")
        after = policy_times() if observe_policy else {}
        check(threads == {t.name for t in (proc / "task").iterdir()}, "VMM threads changed")
        text = (root / "trace").read_text()
        counts.update(summarize(text, target))
        if observe_policy:
            counts.update(fault_cpus(text, target, before, after))
    finally:
        (root / "tracing_on").write_text("0")
        (event / "enable").write_text("0")
        root.rmdir()
