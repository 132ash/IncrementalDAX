"""Compile the real window predicates and the established stream regression fixture."""
from importlib import import_module
from pathlib import Path
import shutil
import subprocess

import pytest

from evaluation.file_io.refault import page_order

seq = import_module("improvements.standard-kvm.tests.test_sequential_guest")
TESTS = Path(__file__).resolve().parent

WINDOW_TEST = r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
typedef unsigned long u64, pgoff_t;
#define PAGE_SHIFT 12
#define PAGE_SIZE (1UL << PAGE_SHIFT)
#define SZ_2M (512 * PAGE_SIZE)
#define PAGE_ALIGNED(n) (!((n) & (PAGE_SIZE - 1)))
#define min(a,b) ((a) < (b) ? (a) : (b))
#define min_t(t,a,b) min((t)(a),(t)(b))
#define READ_ONCE(x) (x)
#include "standard_stream.h"
struct extent { u64 binding, generation, logical, length; };
struct native_binding { struct extent extent; u64 base, length; };
struct native_source {
    struct native_binding *binding;
    struct extent extent;
    u64 window_epoch, window_used, mapped_offset;
    bool pages_held, window_token;
    int refs;
};
struct native_entry { struct native_source *source; pgoff_t index, order; };
struct catalog_extent { struct native_binding *binding; u64 logical, offset, length; };
struct catalog_inode { u64 resolved_epoch; bool dirty; };
struct standard_scratch { u64 *stream, state; };
struct xarray { void *slots[1024]; int locked; };
struct address_space { struct xarray i_pages; u64 idax_catalog_seq; };
#define xa_lock_irq(x) assert(!(x)->locked++)
#define xa_unlock_irq(x) assert(!--(x)->locked)
#define xa_load(x,i) (assert((x)->locked), (x)->slots[i])
#define PRIVATE ((void *)1)
#define xa_is_value(v) ((v) != PRIVATE)
#define value_entry(v) ((struct native_entry *)(v))
#define refcount_inc(x) (++*(x))
#include "window.h"

int main(void)
{
    struct native_binding b = { {1, 9, 0, 0}, 0, 2*SZ_2M }, other = b;
    struct catalog_extent run = { &b, 0, 0, 2*SZ_2M };
    struct catalog_inode ci = { .resolved_epoch = 1 };
    struct address_space m = { .idax_catalog_seq = 3 };
    u64 i = 4, pos = i * PAGE_SIZE;
    u64 state = standard_commit((struct standard_step){.stage=64}, 1, i, 0, 64);
    struct standard_scratch tmp = { &state, state };
    struct native_source s = { &b, {1, 9, 2*PAGE_SIZE, 16*PAGE_SIZE},
                               1, 2, 2*PAGE_SIZE, true, false, 1 };
    struct native_entry prev = { &s, i-1, 0 };
    #define SPAN(end) standard_window_span(&tmp, &ci, &run, 1, pos, end)
    #define GET() standard_window_previous(&m, &run, 1, pos, 3)
    assert(SPAN(SZ_2M) == 16 && SPAN(pos+2*PAGE_SIZE-1) == 1);
    assert(!SPAN(pos+PAGE_SIZE-1));
    run.length = pos + 5*PAGE_SIZE;
    assert(SPAN(SZ_2M) == 5);
    run.length = pos;
    assert(!SPAN(SZ_2M));
    run.length = 2*SZ_2M;
    b.length = pos + 7*PAGE_SIZE;
    assert(SPAN(SZ_2M) == 7);
    b.length = 2*SZ_2M;
    run.offset = SZ_2M-pos-3*PAGE_SIZE;
    assert(SPAN(SZ_2M) == 3);
    run.offset++;
    assert(!SPAN(SZ_2M));
    run.offset = 0;
    ci.dirty = true; /* Even a single-byte overwrite disables reuse. */
    assert(!SPAN(SZ_2M));
    ci.dirty = false;
    ci.resolved_epoch++;
    assert(!SPAN(SZ_2M));
    ci.resolved_epoch--;
    state++;
    assert(!SPAN(SZ_2M));
    tmp.state = state = standard_commit((struct standard_step){.stage=16}, 1, i, 0, 4);
    assert(SPAN(SZ_2M) == 4);
    pos += PAGE_SIZE;
    assert(!SPAN(SZ_2M));
    pos -= PAGE_SIZE;

    assert(!GET());
    m.i_pages.slots[i-1] = PRIVATE;
    assert(!GET());
    m.i_pages.slots[i-1] = &prev;
    m.i_pages.slots[i] = PRIVATE;
    assert(!GET());
    m.i_pages.slots[i] = NULL;
    m.idax_catalog_seq++;
    assert(!GET());
    m.idax_catalog_seq--;
    run.binding = &other;
    assert(!GET());
    run.binding = &b;
    b.extent.generation++;
    assert(!GET());
    b.extent.generation--;
    s.window_epoch++;
    assert(!GET());
    s.window_epoch--;
    s.window_token = true;
    assert(!GET());
    s.window_token = false;
    s.pages_held = false;
    assert(!GET());
    s.pages_held = true;
    s.window_used--;
    assert(!GET());
    s.window_used++;
    s.extent.length = 2*PAGE_SIZE;
    assert(!GET());
    s.extent.length = 16*PAGE_SIZE;
    run.offset += PAGE_SIZE;
    assert(!GET());
    run.offset = 0;
    assert(s.refs == 1 && GET() == &s && s.refs == 2);
    assert(!m.i_pages.locked && !m.i_pages.slots[i]);
}
"""


@pytest.fixture(scope="module")
def patched_window(tmp_path_factory):
    root = tmp_path_factory.mktemp("window-guest")
    dest = root / "drivers/block/idax"
    dest.mkdir(parents=True)
    src = TESTS.parents[2] / "idaxfs/linux/idax"
    for name in ("native_catalog.inc", "native_block.inc", "native_cache.c"):
        shutil.copy(src / name, dest)
    for name in ("standard_stream.inc", "standard_stream.h"):
        shutil.copy(src / "standard-kvm" / name, dest)
    # guest.patch and report.patch do not touch the selected contexts.
    for patch in ("fast.patch", "sequential.patch", "window.patch"):
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1",
                        "-i", src / "standard-kvm" / patch], cwd=root, check=True)
    catalog = (dest / "native_catalog.inc").read_text()
    helpers = catalog[catalog.index("static unsigned int standard_window_span"):
                      catalog.index("static int catalog_activate_range")]
    (root / "window.h").write_text(helpers)
    (root / "standard_stream.inc").write_text(seq.INTERLEAVE)
    prelude = seq.PRELUDE.replace("int unused;", "unsigned long *stream, state;")
    for name, source in (("bounds", WINDOW_TEST), ("sequential", prelude + seq.SCENARIOS)):
        subprocess.run(["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-I", root, "-I", dest, "-I", TESTS, "-x", "c", "-", "-o", root / name],
                       input=source, text=True, check=True)
    return root


def test_window_ownership(patched_window):
    subprocess.run([patched_window / "bounds"], check=True, cwd=patched_window)


@pytest.mark.parametrize("order", ["pread", "shuffle"])
@pytest.mark.parametrize("installed", [False, True])
def test_window_demand(patched_window, order, installed):
    subprocess.run([patched_window / "sequential", str(int(installed)), str(int(order == "pread"))],
                   input=" ".join(map(str, page_order(order))), text=True, check=True, cwd=patched_window)
