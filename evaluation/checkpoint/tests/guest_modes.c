// SPDX-License-Identifier: GPL-2.0-only
/* Shared sparse XArray, metadata spy and one-page activation checks. */
#include <errno.h>
#define noinline __attribute__((noinline))
#define mapping_idax_native(m) native
#define atomic64_inc(n) (++*(n))
static int native = 1, short_read, count_writes;
static unsigned int standard_read_opt, standard_installed_hits, standard_single_hits;
static unsigned int standard_short_skips, activations;
static int error;
#ifdef TEST_WINDOW
struct standard_scratch { unsigned long *stream, state; };
#else
struct standard_scratch { int unused; };
#endif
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

#ifdef TEST_SEQUENTIAL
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
#else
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
#endif
