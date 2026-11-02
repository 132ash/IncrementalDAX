#!/usr/bin/env python3
"""Guest filesystem UAPI and checkpoint timing helpers."""
import ctypes as C
import importlib.util
import json
import os
from pathlib import Path
import random
import sys
import time

sys.path.insert(0, '/host/tests/guest/shared')
spec = importlib.util.spec_from_file_location('a12', '/host/tests/guest/checkpoint/guest_test.py')
a12 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a12)
a10, a11 = a12.a10, a12.a11
from guest_test import PAGE, Extent, create, destroy, wait_file, run


def timed(f):
    start = time.perf_counter_ns()
    result = f()
    return result, (time.perf_counter_ns() - start) / 1e6
