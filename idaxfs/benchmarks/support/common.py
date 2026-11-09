#!/usr/bin/env python3
"""Matched real-KVM checkpoint measurements; boot/fixture/waits reported separately."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
import run as a9


def report(vm, marker):
    if getattr(vm, 'control_channel', None):
        return vm.control_channel.receive(marker)
    vm.wait(marker)
    return json.loads(next(s.split(marker + ' ', 1)[1] for s in reversed(vm.seen) if marker + ' ' in s))


class Profile:
    def __init__(self):
        self.ms, self.calls = defaultdict(float), Counter()

    def time(self, name, function, *args, **kwargs):
        start = time.perf_counter_ns()
        try:
            return function(*args, **kwargs)
        finally:
            self.ms[name] += (time.perf_counter_ns() - start) / 1e6
            self.calls[name] += 1


class TimedQMP:
    def __init__(self, actual):
        self.actual, self.profile = actual, Profile()

    def execute(self, name, args=None, fd=None):
        return self.profile.time(name, self.actual.execute, name, args, fd)
