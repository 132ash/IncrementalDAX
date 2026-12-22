// SPDX-License-Identifier: GPL-2.0-only
/* Compile the actual candidate against a versioned extent and a sparse
 * index. Concurrency cases model specific interleavings, not kernel locks. */
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
typedef unsigned long u64, pgoff_t;
typedef long loff_t;
#define PAGE_SHIFT 12
#define PAGE_SIZE (1UL << PAGE_SHIFT)
#define PAGE_ALIGNED(n) (!((n) & (PAGE_SIZE - 1)))
#define min(a,b) ((a) < (b) ? (a) : (b))
#define max(a,b) ((a) > (b) ? (a) : (b))
#define min_t(t,a,b) min((t)(a),(t)(b))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x) = (v))
#define cmpxchg(p,o,n) __sync_val_compare_and_swap(p,o,n)
#include "standard_stream.h"

struct extent { u64 binding, generation; };
struct native_binding { struct extent extent; u64 base, length; };
struct device { u64 physical; };
struct native_source {
    struct native_binding *binding;
    struct device *dev;
    struct extent extent;
    bool window_token;
};
struct native_entry { struct native_source *source; pgoff_t index, order, pfn; };
struct catalog_extent { struct native_binding *binding; u64 logical, offset, length; };
struct catalog_inode {
    u64 generation, resolved_epoch, count, start, end;
    bool dirty;
    struct catalog_extent extents[1];
};
struct xarray { void *slots[1024]; };
struct native_catalog { u64 epoch; struct xarray inodes; bool lock; };
struct super { struct native_catalog *s_idax_catalog; };
struct inode { struct super *i_sb; u64 i_ino, i_generation, size; };
struct address_space { struct inode *host; struct xarray i_pages; };
struct file { struct address_space *f_mapping; struct { u64 idax_stream; } f_ra; };
struct kiocb { struct file *ki_filp; loff_t ki_pos; };
struct iov_iter { size_t count; };
#define VM_READ 1UL
#define VM_WRITE 2UL
#define VM_EXEC 4UL
#define VM_MAYSHARE 128UL
struct vm_area_struct { unsigned long vm_start, vm_end, vm_pgoff, vm_flags; };
#define iov_iter_count(it) ((it)->count)
#define i_size_read(inode) ((inode)->size)
#define catalog_dirty_first(ci) ((ci)->start)
#define catalog_dirty_last(ci) ((ci)->end)
#define entry_pfn(e,i) ((e)->pfn + (i) - (e)->index)
#define entry_value(e) ((void *)(e))
#define value_entry(v) ((struct native_entry *)(v))
#define PRIVATE ((void *)1)
#define xa_is_value(v) ((v) != PRIVATE)
#define xa_load(x,i) ((x)->slots[i])
#define xa_lock_irq(x) ((void)0)
#define xa_unlock_irq(x) ((void)0)
#define mutex_trylock(p) (!*(p))
#define mutex_unlock(p) ((void)0)
#define standard_enabled(flag) ((flag) == STANDARD_READ)
#define XA_PRESENT 1
static void *xa_find(struct xarray *xa, unsigned long *i, unsigned long last, int mode)
{
    assert(mode == XA_PRESENT && last < 1024);
    for (; *i <= last; ++*i)
        if (xa_load(xa, *i)) return xa_load(xa, *i);
    return NULL;
}

static unsigned int sent, kind;
static unsigned long lo, hi, lookups, metadata_end;
static bool fail;
static void entry_predict(struct native_source *s, u64 offset, unsigned int pages, unsigned int op)
{
    assert(!s->window_token && PAGE_ALIGNED(offset) && pages >= 2 && pages <= 512);
    lo = offset >> PAGE_SHIFT;
    hi = lo + pages;
    kind = op;
    sent++;
}

static int block_resolve(struct address_space *m, pgoff_t first, pgoff_t last)
{
    assert(m && last > first);
    lookups++;
    metadata_end = last;
    return fail && last > first + 1 ? -1 : 0;
}
#include "standard_stream.inc"

int main(void)
{
    struct native_binding b = { {1, 9}, 0, 1024 * PAGE_SIZE };
    struct device device = {0};
    struct native_source s = { &b, &device, {1, 9}, false };
    struct native_entry e = { &s, 0, 10, 0 };
    struct catalog_inode ci = { .generation = 5, .resolved_epoch = 1, .count = 1,
                                .extents = {{&b, 0, 0, 1024 * PAGE_SIZE}} };
    struct native_catalog c = { .epoch = 1 };
    struct super sb = { &c };
    struct inode inode = { &sb, 0, 5, 1024 * PAGE_SIZE };
    struct address_space m = { .host = &inode };
    struct vm_area_struct v = { .vm_end = 1024 * PAGE_SIZE, .vm_flags = VM_READ | VM_MAYSHARE };
    struct file file = { .f_mapping = &m };
    struct kiocb io = { &file, PAGE_SIZE };
    struct iov_iter to = { PAGE_SIZE };
    u64 stream = 0, stale;
    unsigned int i;

    c.inodes.slots[0] = &ci;
    for (i = 0; i < 1024; i++) m.i_pages.slots[i] = &e;
    for (i = 0; i < 1024; i++) {
        standard_advance(&m, &e, &stream, stream, i, NULL);
        if (!i) assert(!sent);
        if (i == 1) assert(sent == 1 && kind == 5 && lo == 2 && hi == 18);
        if (i == 17) assert(sent == 2 && lo == 18 && hi == 82);
        if (i == 81) assert(sent == 3 && lo == 82 && hi == 594);
    }
    assert(sent == 4 && lo == 594 && hi == 1024);
    stream = sent = 0;
    while (scanf("%u", &i) == 1)
        standard_advance(&m, &e, &stream, stream, i, NULL);
    assert(!sent);

    /* Independent aliases get separate first faults. */
    stream = 0;
    standard_advance(&m, &e, &stream, stream, 0, &v);
    assert(sent == 1 && kind == 6 && lo == 0 && hi == 16);
    v.vm_pgoff = 7;
    v.vm_end = 3 * PAGE_SIZE;
    stale = 0;
    standard_advance(&m, &e, &stale, stale, 7, &v);
    assert(sent == 2 && lo == 7 && hi == 10);
    v.vm_pgoff = 0;
    v.vm_end = 1024 * PAGE_SIZE;
    for (i = 16; i < 1024; i += 16)
        standard_advance(&m, &e, &stream, stream, i, &v);
    assert(sent == 6 && hi == 1024);

    /* Private, writable, executable and unreadable aliases must not
     * generate op 6 even with confirmed progress across several windows. */
    const unsigned long blocked[] = {
        VM_READ, VM_READ | VM_EXEC, VM_READ | VM_MAYSHARE | VM_WRITE,
        VM_READ | VM_MAYSHARE | VM_EXEC, VM_MAYSHARE
    };
    for (unsigned int j = 0; j < sizeof(blocked) / sizeof(blocked[0]); j++) {
        v.vm_flags = blocked[j];
        stale = 0;
        for (i = 0; i < 1024; i += 16)
            standard_advance(&m, &e, &stale, stale, i, &v);
        assert(stale == stream && sent == 6);
    }

    /* Concurrent update and root switch both lose previous growth. */
    stream = sent = 0;
    standard_advance(&m, &e, &stream, stream, 0, NULL);
    stale = stream;
    standard_advance(&m, &e, &stream, stream, 31, NULL);
    standard_advance(&m, &e, &stream, stale, 1, NULL);
    assert(!sent && !stream);
    c.epoch++;
    standard_advance(&m, &e, &stale, stale, 1, NULL);
    assert(!sent);
    c.epoch--;

    /* Expanded lookup failure falls back to exactly the demand page. */
    standard_advance(&m, &e, &stream, stream, 0, NULL);
    file.f_ra.idax_stream = stream;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2));
    assert(lookups == 1 && metadata_end == 18);
    fail = true;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2));
    assert(lookups == 3 && metadata_end == 2);
    to.count--;
    assert(!standard_resolve(&io, &to, &c, inode.size, 2));
    assert(lookups == 4 && metadata_end == 2);

    /* Legacy multi-page reads use their locked entry even if the catalog
     * still covers a longer run. The same check bounds the fault-around
     * run by its VMA and drops all requests on catalog contention. */
    inode.size = PAGE_SIZE + 37;
    assert(!standard_legacy_pages(&m, &e, 0, 2, 2));
    inode.size = 5 * PAGE_SIZE + 37;
    assert(standard_legacy_pages(&m, &e, 0, 16, 16) == 5);
    assert(standard_legacy_pages(&m, &e, 0, 16, 3) == 3);
    assert(standard_legacy_pages(&m, &e, 1, 2, 16) == 2);
    c.lock = true;
    assert(!standard_legacy_pages(&m, &e, 0, 3, 3));
    c.lock = false;
    inode.size = 1024 * PAGE_SIZE;

    /* Revalidate after a writer, truncation, alias change, generation
     * reuse and a private replacement. An unresolved hole cannot be used. */
    e.order = 0;
    for (i = 1; i < 1024; i++) m.i_pages.slots[i] = NULL;
    assert(standard_limit(&m, &c, &e, 1, 0, 32) == 32);
    ci.extents[0].length = 6 * PAGE_SIZE;
    assert(standard_limit(&m, &c, &e, 1, 0, 32) == 6);
    ci.dirty = true;
    ci.start = 4 * PAGE_SIZE + 2;
    ci.end = ci.start + 1;
    assert(standard_limit(&m, &c, &e, 1, 0, 32) == 4);
    assert(standard_legacy_pages(&m, &e, 0, 16, 16) == 4);
    ci.dirty = false;
    inode.size = 3 * PAGE_SIZE - 1;
    assert(standard_limit(&m, &c, &e, 1, 0, 32) == 2);
    inode.size = 1024 * PAGE_SIZE;
    s.window_token = true;
    assert(!standard_limit(&m, &c, &e, 1, 0, 32));
    s.window_token = false;
    b.extent.generation++;
    assert(!standard_limit(&m, &c, &e, 1, 0, 32));
    b.extent.generation--;
    m.i_pages.slots[3] = PRIVATE;
    assert(standard_limit(&m, &c, &e, 1, 0, 32) == 3);
    assert(standard_legacy_pages(&m, &e, 0, 16, 16) == 3);
    m.i_pages.slots[0] = PRIVATE;
    assert(!standard_limit(&m, &c, &e, 1, 0, 32));
    return 0;
}
