#!/usr/bin/env python3
"""Python allocation measurements, separate from latency benchmarks."""
import ast
import gc
import json
from pathlib import Path
import random
import sys
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'linux/qemu'))
from runtime_table import RuntimeTable

source = ROOT / 'build/performance-baseline/linux/qemu/checkpoint.py'
node = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'merge')
namespace = {}
exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), namespace)
legacy = namespace['merge']
rows = []
for mib, rounds in ((32, 1), (128, 1), (32, 20)):
    length = mib << 20
    table = dict(length=length, generation=1, extents=[dict(logical=0, offset=0, length=length,
                                                         binding=0, generation=1)])
    rng = random.Random(71)
    deltas = [dict(length=length, generation=g + 2, extents=[
        dict(logical=p * 4096, offset=i * 4096, length=4096, binding=g + 1, generation=1)
        for i, p in enumerate(sorted(rng.sample(range(length // 4096), 64)))]) for g in range(rounds)]
    row = dict(mib=mib, changed_pages_per_round=64, rounds=rounds)
    for mode in ('before', 'after'):
        gc.collect()
        tracemalloc.start()
        current = table if mode == 'before' else RuntimeTable(table)
        for delta in deltas:
            if mode == 'before':
                current = legacy(current, delta)
            else:
                current.apply(delta)
        gc.collect()
        retained, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        row[mode] = dict(retained_bytes=retained, peak_bytes=peak)
        del current
    rows.append(row)
(ROOT / 'performance/results/mapping-memory.json').write_text(json.dumps(dict(
    scope='tracemalloc Python allocations only; inputs pre-created; excludes interpreter, QEMU, guest, disk and export',
    cases=rows), indent=2) + '\n')
print(json.dumps(rows, indent=2))
