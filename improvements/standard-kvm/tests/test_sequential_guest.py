"""The metadata shortcut applies only inside a confirmed pread window."""
from importlib import import_module
from pathlib import Path
import shutil
import subprocess

import pytest

from evaluation.file_io.refault import page_order


# Share the sparse XArray, metadata spy and one-page activation assertions.
fast = import_module("improvements.standard-kvm.tests.test_fast_guest")
PRELUDE = fast.HARNESS.split("\nint main(", 1)[0]

# Model one mutation immediately after observing a selected stream or epoch.
INTERLEAVE = r"""
static u64 *interleave;
#undef READ_ONCE
#define READ_ONCE(x) ({                                           \
    __typeof__(x) observed = (x);                                 \
    if (sizeof(x) == sizeof(*interleave) &&                        \
        interleave == (void *)&(x)) {                              \
        ++*interleave;                                             \
        interleave = NULL;                                         \
    }                                                              \
    observed;                                                      \
})
#include "drivers/block/idax/standard_stream.inc"
"""

SCENARIOS = r"""
int main(int argc, char **argv)
{
    struct native_binding b = { {1, 9}, 0, 1024 * PAGE_SIZE };
    struct device device = {0};
    struct native_source s = { &b, &device, {1, 9}, false };
    struct native_entry entries[1024];
    struct catalog_inode ci = { .generation = 5, .resolved_epoch = 1, .count = 1,
                                .extents = {{&b, 0, 0, 1024 * PAGE_SIZE}} };
    struct native_catalog c = { .epoch = 1 };
    struct super sb = { &c };
    struct inode inode = { &sb, 0, 5, 1024 * PAGE_SIZE };
    struct address_space m = { .host = &inode };
    struct file file = { .f_mapping = &m };
    struct kiocb io = { &file, 0 };
    struct iov_iter to = { PAGE_SIZE };
    u64 *stream = &file.f_ra.idax_stream;
    unsigned int i, seen = 0;

    assert(argc == 3);
    bool installed = argv[1][0] == '1';
    bool sequential = argv[2][0] == '1';
    standard_read_opt = count_writes = 1;
    c.inodes.slots[0] = &ci;
    for (i = 0; i < 1024; i++) {
        entries[i] = (struct native_entry){ &s, i, 0, i };
        if (installed) m.i_pages.slots[i] = &entries[i];
    }
    while (scanf("%u", &i) == 1) {
        assert(i < 1024);
        io.ki_pos = i * PAGE_SIZE;
        /* Four renewals and the initial and final pages have no positive
         * remaining distance. No adjacent pair occurs in the shuffle. */
        bool interior = sequential && i > 1 && i < 1023 && i != 17 && i != 81 && i != 593;
        unsigned long before = lookups;
        int ret = standard_resolve(&io, &to, &c, inode.size, i + 1);
        assert(ret == (interior ? -ENODATA : 0));
        assert(lookups == before + !(interior && installed));
        if (!interior || !installed) {
            unsigned int end = i + 1;
            if (sequential) {
                if (i == 1) end = 18;
                if (i == 17) end = 82;
                if (i == 81) end = 594;
                if (i == 593) end = 1024;
            }
            assert(metadata_end == end);
        }
        m.i_pages.slots[i] = &entries[i];
        standard_advance(&m, &entries[i], stream, *stream, i, NULL);
        if (sequential) {
            if (i == 1) assert(sent == 1 && lo == 2 && hi == 18);
            if (i == 17) assert(sent == 2 && lo == 18 && hi == 82);
            if (i == 81) assert(sent == 3 && lo == 82 && hi == 594);
            if (i == 593) assert(sent == 4 && lo == 594 && hi == 1024);
        }
        seen++;
    }
    assert(seen == 1024 && sent == (sequential ? 4U : 0U));
    assert(standard_installed_hits == (sequential && installed ? 1018U : 0U));
    assert(standard_single_hits == (sequential && !installed ? 1018U : 0U));
    assert(activations == standard_single_hits && !standard_short_skips);

    /* Overlap alone is insufficient. Jump within the advised range or
     * switch epochs and require the original single-page metadata query. */
    *stream = lookups = activations = 0;
    standard_advance(&m, entries, stream, 0, 0, NULL);
    io.ki_pos = PAGE_SIZE;
    fail = true;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2));
    assert(lookups == 2 && metadata_end == 2 && !activations);
    fail = false;
    standard_advance(&m, entries + 1, stream, *stream, 1, NULL);
    io.ki_pos = 3 * PAGE_SIZE;
    assert(!standard_resolve(&io, &to, &c, inode.size, 4) && metadata_end == 4);
    io.ki_pos = 2 * PAGE_SIZE;
    c.epoch++;
    assert(!standard_resolve(&io, &to, &c, inode.size, 3) && metadata_end == 3);
    c.epoch--;
    interleave = &c.epoch;
    assert(!standard_resolve(&io, &to, &c, inode.size, 3));
    assert(!interleave && c.epoch == 2);
    c.epoch--;
    u64 before = *stream;
    interleave = stream;
    assert(!standard_resolve(&io, &to, &c, inode.size, 3));
    assert(!interleave && *stream != before);
    *stream = before;
    to.count--;
    assert(!standard_resolve(&io, &to, &c, inode.size, 3));
    to.count++;
    assert(!standard_resolve(&io, &to, &c, 3 * PAGE_SIZE - 1, 3));
    short_read = 1;
    assert(!standard_resolve(&io, &to, &c, inode.size, 3));
    short_read = 0;
    assert(lookups == 9 && !activations);
    /* A stale binding inside a confirmed window cannot bypass activation.
     * Interleaving a different read resets the stream even on a warm page. */
    b.extent.generation++;
    error = -EIO;
    assert(standard_resolve(&io, &to, &c, inode.size, 3) == -EIO && activations == 1);
    b.extent.generation--;
    u64 stale = *stream;
    standard_advance(&m, entries + 8, stream, stale, 8, NULL);
    standard_advance(&m, entries + 2, stream, stale, 2, NULL);
    assert(!*stream && !standard_resolve(&io, &to, &c, inode.size, 3));
    return 0;
}
"""


@pytest.fixture(scope="module")
def sequential_guest(tmp_path_factory):
    root = tmp_path_factory.mktemp("sequential-guest")
    dest = root / "drivers/block/idax"
    dest.mkdir(parents=True)
    tests = Path(__file__).resolve().parent
    src = tests.parents[2] / "idaxfs/linux/idax"
    # The first guest patch changes neither of these native includes.
    for name in ("native_catalog.inc", "native_block.inc"):
        shutil.copy(src / name, dest)
    for name in ("standard_stream.inc", "standard_stream.h"):
        shutil.copy(src / "standard-kvm" / name, dest)
    for patch in ("fast.patch", "sequential.patch"):
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1",
                        "-i", src / "standard-kvm" / patch], cwd=root, check=True)
    binary = root / "seq"
    (root / "standard_stream.inc").write_text(INTERLEAVE)
    subprocess.run(["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-I", root, "-I", dest, "-I", tests, "-x", "c", "-", "-o", binary],
                   input=PRELUDE + SCENARIOS, text=True, check=True)
    return binary


@pytest.mark.parametrize("order", ["pread", "shuffle"])
@pytest.mark.parametrize("installed", [False, True], ids=["missing", "installed"])
def test_sequential_guest(sequential_guest, order, installed):
    subprocess.run([sequential_guest, str(int(installed)), str(int(order == "pread"))],
                   input=" ".join(map(str, page_order(order))), text=True, check=True)
