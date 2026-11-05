"""Semantic checks against an independent per-page oracle and fake QMP."""
import copy
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'linux/qemu'))
from runtime_table import RuntimeTable
from bindings import BindingManager, authorized_ranges, PAGE


def page(logical, binding, offset=None):
    return dict(logical=logical, offset=logical if offset is None else offset,
                length=PAGE, binding=binding, generation=1)


class RuntimeTests(unittest.TestCase):
    def test_random_overwrites_and_retries(self):
        rng = random.Random(913)
        length = 512 * PAGE
        initial = dict(length=length, generation=1, extents=[dict(page(0, 0), length=length)])
        table = RuntimeTable(initial)
        oracle = [page(n * PAGE, 0) for n in range(512)]
        for generation in range(2, 102):
            changes = sorted(rng.sample(range(512), rng.randrange(1, 48)))
            delta = dict(length=length, generation=generation,
                         extents=[page(n * PAGE, generation, i * PAGE) for i, n in enumerate(changes)])
            wire = dict(delta, compact_extents=True, extents=[
                tuple(e[k] for k in ('logical', 'offset', 'length', 'binding', 'generation'))
                for e in delta['extents']]) if generation % 2 else delta
            table.apply(wire)
            table.apply(wire)
            for e in delta['extents']:
                oracle[e['logical'] // PAGE] = e
            exported = table.export()
            expanded = []
            for e in exported['extents']:
                for off in range(0, e['length'], PAGE):
                    expanded.append(dict(e, logical=e['logical'] + off, offset=e['offset'] + off, length=PAGE))
            self.assertEqual(expanded, oracle)
            self.assertEqual(len(table.base), 1)
            self.assertLessEqual(len(table.overrides), 512)
        bad = dict(delta, generation=table.generation + 1,
                   extents=[page(0, 9), page(length, 9)])
        before = table.export()
        with self.assertRaises(ValueError):
            table.apply(bad)
        self.assertEqual(table.export(), before)
        with self.assertRaises(ValueError):
            table.apply(dict(delta, generation=1))

    def test_pending_and_huge_base_need_no_page_expansion(self):
        # A synthetic TiB address space must still have two base records and
        # one override. No device is allocated; this tests the map algorithm.
        length = 1 << 40
        pending = dict(page(0, (1 << 64) - 1, 0), generation=99)
        table = RuntimeTable(dict(length=length, generation=1, extents=[
            pending, dict(page(PAGE, 0), length=length - PAGE)]))
        table.apply(dict(length=length, generation=2, extents=[page(length - PAGE, 2, 0)]))
        self.assertEqual(len(table.overrides), 1)
        self.assertEqual(len(table.export()['extents']), 3)
        self.assertEqual(table.export()['extents'][0], pending)


class FakeQMP:
    def __init__(self):
        self.records, self.calls = {}, []
        self.identity = None
        self.reject = False

    def execute(self, name, args=None, fd=None):
        args = args or {}
        self.calls.append(name)
        if name == 'getfd':
            if args['fdname'] == 'idax-source':
                st = os.fstat(fd)
                self.identity = st.st_dev, st.st_ino
        elif name == 'x-query-idax':
            return list(self.records.values())
        elif name == 'x-idax-bind-ranges':
            if self.reject:
                raise RuntimeError('injected')
            out = [dict(r, device=self.identity[0], inode=self.identity[1],
                        layer=args['layer'], ready=True, refs=0) for r in args['ranges']]
            self.records.update({b['index']: b for b in out})
            return out
        elif name == 'x-idax-unbind':
            del self.records[args['index']]
        else:
            raise AssertionError(name)


class BindingTests(unittest.TestCase):
    def test_dense_physical_scattered_logical_and_partial_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'leases').mkdir()
            path = root / 'layer'
            path.write_bytes(b'A' * (512 * PAGE))
            path.chmod(0o444)
            st = path.stat()
            extents = [dict(logical=i * 2 * PAGE, length=PAGE, file_offset=(511-i) * PAGE,
                            page=dict(layer=1, offset=(511-i) * PAGE), path=str(path),
                            device=st.st_dev, inode=st.st_ino) for i in range(512)]
            manifest = dict(version=1, delta=True, generation=2, length=1024 * PAGE,
                            catalog=str(root), extents=extents)
            qmp = FakeQMP()
            manager = BindingManager(qmp)
            table = manager.publish(manifest)
            self.assertEqual(qmp.calls.count('getfd'), 2)
            self.assertEqual(qmp.calls.count('x-idax-bind-ranges'), 1)
            self.assertEqual(len(manager.bindings), 1)
            self.assertEqual(len(table['extents']), 512)
            for original, mapped in zip(extents, table['extents']):
                self.assertEqual(original['file_offset'], mapped['offset'])
            self.assertEqual(manager.publish(manifest), table)
            compact = dict(manifest, version=2,
                sources=[dict(layer=1, path=str(path), device=st.st_dev, inode=st.st_ino)],
                extents=[[e['logical'], e['length'], 0, e['file_offset']] for e in extents])
            self.assertEqual(manager.publish(compact), table)
            packed = manager.publish(compact, compact=True)
            self.assertEqual(packed['extents'], [tuple(e[k] for k in
                ('logical', 'offset', 'length', 'binding', 'generation')) for e in table['extents']])
            for row in ([0, PAGE, -1, 0], [0, PAGE, 1, 0], [1, PAGE, 0, 0],
                        [0, PAGE, 0, -PAGE], [0, 0, 0, 0]):
                with self.assertRaises(ValueError):
                    manager.publish(dict(compact, extents=[row]))
            self.assertEqual(qmp.calls.count('getfd'), 2)
            # An acknowledged middle page survives replay; missing sides bind
            # in one batch with two ranges, preserving its address/generation.
            qmp = FakeQMP()
            qmp.records[4] = dict(index=4, generation=7, layer=1, offset=0, length=PAGE,
                **{'file-offset': 256 * PAGE}, device=st.st_dev, inode=st.st_ino, ready=True, refs=1)
            manager = BindingManager(qmp)
            manager.publish(manifest)
            self.assertEqual(qmp.calls.count('x-idax-bind-ranges'), 1)
            self.assertEqual(len(manager.bindings), 3)
            self.assertEqual(qmp.records[4]['generation'], 7)
            self.assertEqual(qmp.records[4]['refs'], 1)

    def test_holes_are_not_authorized_and_batch_failure_preserves_old(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'leases').mkdir()
            path = root / 'layer'
            path.write_bytes(b'Z' * (5 * PAGE))
            path.chmod(0o444)
            st = path.stat()
            manifest = dict(version=1, delta=True, generation=2, length=5 * PAGE, catalog=str(root),
                extents=[dict(logical=i * PAGE, length=PAGE, file_offset=i * PAGE,
                    page=dict(layer=1, offset=i * PAGE), path=str(path), device=st.st_dev, inode=st.st_ino)
                    for i in (0, 2, 4)])
            self.assertEqual(len(authorized_ranges(manifest)), 3)
            qmp = FakeQMP()
            manager = BindingManager(qmp)
            qmp.reject = True
            with self.assertRaises(RuntimeError):
                manager.publish(manifest)
            self.assertEqual(qmp.records, {})
            qmp.reject = False
            manager.publish(manifest)
            self.assertEqual(len(qmp.records), 3)
            self.assertEqual(qmp.calls.count('getfd'), 4)


if __name__ == '__main__':
    unittest.main()
