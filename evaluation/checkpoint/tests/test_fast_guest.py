"""Exercise the patched guest stream with the original sparse mapping fixture."""
from pathlib import Path
import shutil
import subprocess

import pytest

from evaluation.checkpoint.files.refault import page_order


HARNESS = r"""
#include <errno.h>
#define noinline __attribute__((noinline))
#define mapping_idax_native(m) native
#define atomic64_inc(n) (++*(n))
static int native = 1, short_read, count_writes;
static unsigned int standard_read_opt, standard_installed_hits, standard_single_hits;
static unsigned int standard_short_skips, activations;
static int error;
struct standard_scratch { int unused; };
struct address_space;
static int catalog_activate_range(struct address_space *, unsigned long, unsigned long,
                                  unsigned long, struct standard_scratch *);
#define main original_checks
#include "guest_stream.c"
#undef main

/* Keep the original resolver spy. Mock the activation and assert its
 * installation and tail intervals never include any speculative page. */
static int catalog_activate_range(struct address_space *m, pgoff_t first, pgoff_t last,
                                  pgoff_t tail, struct standard_scratch *scratch)
{
    assert(scratch && first + 1 == last && last == tail);
    activations++;
    assert(!block_resolve(m, first, last));
    return error;
}

int main(int argc, char **argv)
{
    struct native_binding b = { {1, 9}, 0, 1024 * PAGE_SIZE }, other = b;
    struct device device = {0};
    struct native_source s = { &b, &device, {1, 9}, false }, after = s;
    struct native_entry entries[1024];
    struct catalog_inode ci = { .generation = 5, .resolved_epoch = 1, .count = 1,
                                .extents = {{&b, 0, 0, 1024 * PAGE_SIZE}} };
    struct native_catalog c = { .epoch = 1 };
    struct super sb = { &c };
    struct inode inode = { &sb, 0, 5, 1024 * PAGE_SIZE };
    struct address_space m = { .host = &inode };
    struct vm_area_struct v = { .vm_end = 3 * PAGE_SIZE, .vm_flags = VM_READ | VM_MAYSHARE };
    struct file file = { .f_mapping = &m };
    struct kiocb io = { &file, 0 };
    struct iov_iter to = { PAGE_SIZE };
    unsigned int i, seen = 0;
    u64 stream;

    assert(argc == 2);
    standard_read_opt = argv[1][0] - '0';
    if (!standard_read_opt)
        return original_checks();
    c.inodes.slots[0] = &ci;
    other.extent.binding = after.extent.binding = 2;
    after.binding = &other;
    for (i = 0; i < 1024; i++)
        entries[i] = (struct native_entry){ &s, i, 0, i };

    /* No adjacent pairs in the measured shuffle. Cold misses resolve
     * exactly one page each, warm hits use the ordinary filemap sentinel. */
    count_writes = 1;
    while (scanf("%u", &i) == 1) {
        assert(i < 1024 && !m.i_pages.slots[i]);
        io.ki_pos = i * PAGE_SIZE;
        int ret = standard_resolve(&io, &to, &c, inode.size, i + 1);
        assert(ret == (standard_read_opt & 1 ? -ENODATA : 0));
        assert(metadata_end == i + 1);
        m.i_pages.slots[i] = &entries[i];
        stream = file.f_ra.idax_stream;
        standard_advance(&m, &entries[i], &file.f_ra.idax_stream, stream, i, NULL);
        seen++;
    }
    assert(seen == 1024 && lookups == seen && !sent);
    assert(activations == (standard_read_opt & 1 ? seen : 0));
    assert(standard_single_hits == activations && !standard_installed_hits);
    file.f_ra.idax_stream = io.ki_pos = 0;
    lookups = activations = standard_single_hits = 0;
    if (standard_read_opt & 1) {
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -ENODATA);
        assert(!lookups && !activations && standard_installed_hits == 1);
        b.extent.generation++;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -ENODATA);
        b.extent.generation--;
        s.window_token = true;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -ENODATA);
        s.window_token = false;
        native = 0;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -ENODATA);
        native = 1;
        m.i_pages.slots[0] = PRIVATE;
        error = -EIO;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -EIO);
        error = -ENODATA;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -EOPNOTSUPP);
        assert(activations == 5 && lookups == 5 && standard_single_hits == 3);
        count_writes = error = 0;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -ENODATA);
        m.i_pages.slots[0] = entries;
        assert(standard_resolve(&io, &to, &c, inode.size, 1) == -ENODATA);
        assert(standard_single_hits == 3 && standard_installed_hits == 1);
        count_writes = 1;
    }
    /* No single-page shortcut for a partial request, a partial EOF page,
     * short-read mode, or the established stream's lookahead and retry. */
    lookups = activations = 0;
    to.count--;
    assert(!standard_resolve(&io, &to, &c, inode.size, 1));
    to.count++;
    io.ki_pos = 1;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2));
    io.ki_pos = 0;
    assert(!standard_resolve(&io, &to, &c, PAGE_SIZE - 1, 1));
    short_read = 1;
    assert(!standard_resolve(&io, &to, &c, inode.size, 1));
    short_read = 0;
    standard_advance(&m, entries, &file.f_ra.idax_stream, 0, 0, NULL);
    io.ki_pos = PAGE_SIZE;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2) && metadata_end == 18);
    fail = true;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2) && metadata_end == 2);
    assert(!activations && lookups == 7);

    /* Clip the run at a physical binding change. A suppressed request
     * still checks the next run at its first page, starting at 16 again. */
    for (unsigned int span = 1; span <= 4; span++) {
        unsigned int boundary = 2 + span;
        bool dropped = (standard_read_opt & 2) && span >= 2 && span < 4;
        unsigned int first = span >= 2 && !dropped;
        for (i = 0; i < 1024; i++)
            entries[i].source = i < boundary ? &s : &after;
        stream = sent = standard_short_skips = 0;
        for (i = 0; i < boundary; i++) {
            standard_advance(&m, &entries[i], &stream, stream, i, NULL);
            if (i == 1) {
                assert((stream & 1023) == 1);
                if (dropped) assert(((stream >> 10) & 1023) == span);
                if (first) assert(kind == 5 && lo == 2 && hi == boundary);
            }
        }
        assert(sent == first && standard_short_skips == dropped);
        standard_advance(&m, &entries[i], &stream, stream, i, NULL);
        assert(sent == first + 1 && kind == 5 && lo == i + 1 && hi == i + 17);
        if (dropped) {
            u64 stale;
            stream = sent = 0;
            standard_advance(&m, entries, &stream, stream, 0, NULL);
            stale = stream;
            stream = 0;
            standard_advance(&m, entries + 1, &stream, stale, 1, NULL);
            assert(!stream && !sent && standard_short_skips == 1);
            count_writes = 0;
            stream = stale;
            standard_advance(&m, entries + 1, &stream, stream, 1, NULL);
            assert(stream && !sent && standard_short_skips == 1);
            count_writes = 1;
        }
    }
    stream = sent = 0;
    standard_advance(&m, entries, &stream, stream, 0, &v);
    assert(sent == 1 && kind == 6 && lo == 0 && hi == 3);
    assert(!standard_short_skips);
    return 0;
}
"""


@pytest.fixture(scope="module")
def guest(tmp_path_factory):
    root = tmp_path_factory.mktemp("fast-guest")
    dest = root / "drivers/block/idax"
    dest.mkdir(parents=True)
    tests = Path(__file__).resolve().parent
    src = tests.parents[2] / "idaxfs/linux/idax"
    # guest.patch changes only native_cache.c and native_short_read.inc.
    # These four inputs are identical before and after that first patch.
    for name in ("native_catalog.inc", "native_block.inc"):
        shutil.copy(src / name, dest)
    for name in ("standard_stream.inc", "standard_stream.h"):
        shutil.copy(src / "standard-kvm" / name, dest)
    subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1",
                    "-i", src / "standard-kvm/fast.patch"], cwd=root, check=True)
    binary = root / "fast"
    subprocess.run(["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-I", dest, "-I", tests, "-x", "c", "-", "-o", binary],
                   input=HARNESS, text=True, check=True)
    return binary


@pytest.mark.parametrize("mode", ["0", "1", "2", "3"],
                         ids=["original", "metadata", "short-runs", "both"])
def test_fast_guest(guest, mode):
    subprocess.run([guest, mode], input=" ".join(map(str, page_order("shuffle"))),
                   text=True, check=True)
