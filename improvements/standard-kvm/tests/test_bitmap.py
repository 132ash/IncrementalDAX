"""Exercise the guest's sparse registration, cursor and range checks without a VM.

Compile the real functions against one inode, unbalanced tree links and a
deterministic extent lookup. Locking, reclaim and the filesystem need VM tests.
"""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


DRIVER = Path(__file__).resolve().parents[3] / "idaxfs/linux/idax"


def fragment(text, start, end):
    first = text.index(start)
    return text[first:text.index(end, first)]


def function(text, signature):
    return fragment(text, signature, "\n}") + "\n}\n"


STUBS = r"""
#include <assert.h>
#include <malloc.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include "uapi.h"

typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t s64, atomic64_t;
typedef unsigned long pgoff_t;
struct rb_node { struct rb_node *rb_left, *rb_right; };
struct rb_root { struct rb_node *rb_node; };
#define rb_entry(p, t, member) ((t *)((char *)(p) - offsetof(t, member)))
#define rb_link_node(n, parent, link) (*(link) = (n))
#define rb_insert_color(n, root) ((void)0)
static void rb_erase(struct rb_node *n, struct rb_root *root) {
    assert(n == root->rb_node && !n->rb_left && !n->rb_right);
    root->rb_node = NULL;
}
#define DECLARE_BITMAP(name, n) unsigned long name[(n + 63) / 64]
#define PAGE_SHIFT 12
#define PAGE_SIZE (1UL << PAGE_SHIFT)
#define PAGE_ALIGNED(x) (!((x) & (PAGE_SIZE - 1)))
#define SZ_16M (16UL << 20)
#define SZ_64M (64UL << 20)
#define U64_MAX UINT64_MAX
#define READ_ONCE(x) (x)
#define min(a,b) ((a) < (b) ? (a) : (b))
#define min_t(t,a,b) min((t)(a), (t)(b))
#define round_down(x,y) ((x) & ~((typeof(x))(y) - 1))
#define struct_size(p, member, n) (sizeof(*(p)) + (n) * sizeof(*(p)->member))
#define kzalloc(size, flags) calloc(1, size)
#define ksize malloc_usable_size
#define kfree free
#define atomic64_add(n,p) (*(p) += (n))
#define atomic64_sub(n,p) (*(p) -= (n))
#define atomic64_inc(p) (++*(p))
#define atomic64_read(p) (*(p))
#define atomic64_add_return(n,p) atomic64_add(n,p)
#define atomic64_try_cmpxchg(p,old,v) ((*(p) = (v)), true)
#define spin_lock_irq(p) ((void)0)
#define spin_unlock_irq(p) ((void)0)
#define spin_lock_irqsave(p, flags) ((flags) = 0)
#define spin_unlock_irqrestore(p, flags) ((void)(flags))
#define ktime_get_ns() 0
#define mapping_idax_native(m) ((m)->native)
#define i_size_read(i) ((i)->size)
#define IS_ENCRYPTED(i) false
#define handoff_candidates(ino,n) ((void)0)
static unsigned long ram_pages = 1024;
#define totalram_pages() ram_pages
static bool __test_and_set_bit(unsigned int n, unsigned long *p) {
    assert(n < 64);
    unsigned long old = *p;
    *p |= 1UL << n;
    return (old >> n) & 1;
}
static bool __test_and_clear_bit(unsigned int n, unsigned long *p) {
    assert(n < 64);
    unsigned long old = *p;
    *p &= ~(1UL << n);
    return (old >> n) & 1;
}
static unsigned find_next_bit(const unsigned long *p, unsigned end, unsigned i) {
    assert(end <= 64);
    while (i < end && !((*p >> i) & 1)) ++i;
    return i;
}
static unsigned find_next_zero_bit(const unsigned long *p, unsigned end, unsigned i) {
    unsigned long inverse = ~*p;
    return find_next_bit(&inverse, end, i);
}
"""


INODE = r"""
static unsigned int handoff_mode = HANDOFF_INDEXED;
static atomic64_t invalidate_ns;
struct block { u64 minimum; };
struct native_catalog { struct handoff_batch journal; struct block *block; };
struct super_block { struct native_catalog *s_idax_catalog; };
struct address_space { bool native; u64 nrpages; struct inode *host; };
struct ops { bool idax_map; };
struct inode {
    struct super_block *i_sb;
    struct address_space *i_mapping;
    struct ops *i_op;
    unsigned long i_ino, i_generation, size, i_nlink, i_blkbits;
};
static void free_windows(struct rb_node *n) {
    if (!n) return;
    free_windows(n->rb_left);
    free_windows(n->rb_right);
    free(rb_entry(n, struct handoff_window, node));
}
static void handoff_free_file(struct handoff_file *f) {
    free_windows(f->windows.rb_node);
    free(f);
}
/* A gap in the block mapping can occur even inside a registered run. */
static unsigned int indexed_span(struct native_catalog *c, struct inode *inode,
        pgoff_t index, unsigned int run, struct idax_extent *out) {
    if (index == 67) return 0;
    if (index < 67 && 67 - index < run) run = 67 - index;
    *out = (struct idax_extent){index * PAGE_SIZE, (index+9) * PAGE_SIZE, run * PAGE_SIZE, 3, 7};
    return run;
}
"""


INSTALL = r"""
/* Exercise the real dispatch over two batches, counting any second walk. */
#define handoff_run(m, src, index, n, installed, batch) ((void)(src), ++calls, *(installed) += (n), 0)
#define entry_compact(m, src) (++compactions, 0)
#define entry_install_run(...) (abort(), -1)
static unsigned int check_install(unsigned int mode) {
    unsigned int calls = 0, compactions = 0, i;
    int ret = 0;
    struct idax_native_install a = {.reserved = IDAX_NATIVE_HANDOFF, .count = 1};
    struct idax_extent extents[] = {{.length = 65 * PAGE_SIZE}};
    struct native_source *sources[] = {NULL};
    handoff_mode = mode;
    /* INSTALL_LOOP */
    assert(!ret && calls == 2 && a.installed == 65);
    return compactions;
}
"""


CASES = r"""
static void check_removal(struct native_catalog *c, struct inode *inode) {
    struct handoff_batch *b = &c->journal;
    struct address_space *m = inode->i_mapping;
    s64 rejected = journal_counts[J_REJECT];
    indexed_record(c, inode, 62, 66);
    struct handoff_file *f = b->recent;
    size_t bytes = f->allocated, window = ksize(f->recent);
    struct idax_extent span = {62 * PAGE_SIZE, 71 * PAGE_SIZE, 5 * PAGE_SIZE, 3, 7};
    for (handoff_mode = 0; handoff_mode < HANDOFF_INDEXED; ++handoff_mode)
        idax_handoff_removed(m, 62, 5);
    inode->i_generation++;
    idax_handoff_removed(m, 62, 5);
    inode->i_generation--;
    assert(journal_counts[J_REJECT] == rejected && indexed_validate(c, inode, f, &span, 1));

    idax_handoff_removed(m, 64, 1);
    assert(!indexed_validate(c, inode, f, &span, 1));
    struct idax_catalog_ranges a = {};
    struct idax_catalog_range rows[2];
    unsigned int budget = 8;
    assert(indexed_collect(c, inode, f, &a, rows, 2, &budget) == 2 && budget == 4);
    assert(rows[0].extent.logical == 62 * PAGE_SIZE && rows[0].extent.length == 2 * PAGE_SIZE);
    assert(rows[1].extent.logical == 65 * PAGE_SIZE && rows[1].extent.length == 2 * PAGE_SIZE);
    idax_handoff_removed(m, 63, 3);
    idax_handoff_removed(m, 63, 3);
    assert(journal_counts[J_REJECT] == rejected + 3 && b->bytes == bytes);
    pgoff_t i = 0;
    assert(indexed_next(f, &i, 67) == 1 && i == 62);
    ++i;
    assert(indexed_next(f, &i, 67) == 1 && i == 66);

    idax_handoff_removed(m, 66, 1);
    assert(!f->recent && !f->windows.rb_node && f->allocated == bytes - window);
    assert(b->bytes == f->allocated && journal_counts[J_BYTES] == b->bytes);
    idax_handoff_removed(m, 66, 1);
    assert(journal_counts[J_REJECT] == rejected + 4 && !f->recent);
    indexed_record(c, inode, 63, 66);
    assert(indexed_validate(c, inode, f, &span, 1) && f->recent && b->bytes == bytes);
    idax_handoff_removed(m, 62, 5);
    assert(journal_counts[J_REJECT] == rejected + 9);
    assert(!b->files.rb_node && !b->recent && !b->bytes && !journal_counts[J_BYTES]);
    indexed_record(c, inode, 62, 66);
    assert(indexed_validate(c, inode, b->recent, &span, 1));
    handoff_invalidate(inode);
}

static void check_budget(struct native_catalog *c, struct inode *inode) {
    struct handoff_batch *b = &c->journal;
    s64 missed = journal_counts[J_MISSED];
    pgoff_t i = 128;
    /* Account for other files without allocating them in the test. */
    ram_pages = (4UL << 30) / PAGE_SIZE;
    b->bytes = journal_counts[J_BYTES] = SZ_16M;
    for (handoff_mode = 1; handoff_mode <= 2; ++handoff_mode)
        assert(!handoff_file_get(b, inode, true));
    handoff_mode = HANDOFF_INDEXED;
    indexed_record(c, inode, 64, 64);
    struct handoff_file *f = b->recent;
    assert(f && f->recent && b->bytes == SZ_16M + f->allocated);
    size_t window = ksize(f->recent);

    b->bytes = journal_counts[J_BYTES] = SZ_64M; /* 4 GiB / 64 */
    indexed_record(c, inode, 128, 128);
    assert(journal_counts[J_MISSED] == missed + 1 && !indexed_next(f, &i, 129));
    assert(b->bytes == SZ_64M && journal_counts[J_BYTES] == SZ_64M);
    b->bytes = journal_counts[J_BYTES] = SZ_64M - window;
    indexed_record(c, inode, 128, 128);
    i = 128;
    assert(indexed_next(f, &i, 129) == 1 && i == 128);
    assert(b->bytes == SZ_64M && journal_counts[J_BYTES] == SZ_64M);
    b->bytes = journal_counts[J_BYTES] = f->allocated;
    handoff_invalidate(inode);
    assert(!b->bytes && !journal_counts[J_BYTES]);
}

int main(void) {
    struct native_catalog c = {.block = &(struct block){PAGE_SIZE}};
    struct inode inode = {&(struct super_block){&c}, &(struct address_space){true, 20, &inode},
                          &(struct ops){true}, 10, 4, 131 * PAGE_SIZE + 10, 1, PAGE_SHIFT};
    struct handoff_batch *b = &c.journal;
    const pgoff_t far = 1UL << 30;
    indexed_record(&c, &inode, 0, 0);
    indexed_record(&c, &inode, far, far);
    indexed_record(&c, &inode, 62, 68);
    indexed_record(&c, &inode, 63, 64);
    indexed_record(&c, &inode, 129, 131);
    struct handoff_file *f = b->recent;
    assert(f && f->allocated == b->bytes && b->bytes == ksize(f) + 3 * ksize(f->recent));
    assert(journal_counts[J_UNIQUE] == 12 && journal_counts[J_REPEAT] == 2);
    pgoff_t i = 1;
    assert(indexed_next(f, &i, far+1) == 2 && i == 62);
    i += 2;
    assert(indexed_next(f, &i, far+1) == 5 && i == 64);
    i = 65;
    assert(indexed_next(f, &i, 67) == 2 && i == 65);
    i = 69;
    assert(!indexed_next(f, &i, 129));
    i = 132;
    assert(!indexed_next(f, &i, far));
    assert(indexed_next(f, &i, far+1) == 1 && i == far);
    assert(!indexed_next(f, &i, far) && !indexed_next(f, &i, far-1));

    struct idax_catalog_ranges a = {.page = 1};
    struct idax_catalog_range rows[4];
    unsigned int budget = 4;
    assert(indexed_collect(&c, &inode, f, &a, rows, 4, &budget) == 1);
    assert(!budget && a.page == 66 && rows[0].extent.logical == 62 * PAGE_SIZE);
    struct idax_extent e = rows[0].extent;
    assert(e.length == 4 * PAGE_SIZE && indexed_validate(&c, &inode, f, &e, 1));
    e.length += 2 * PAGE_SIZE; /* Includes the missing mapping at page 67. */
    assert(!indexed_validate(&c, &inode, f, &e, 1));
    budget = 20;
    assert(indexed_collect(&c, &inode, f, &a, rows, 1, &budget) == 1 && a.page == 67);
    assert(indexed_collect(&c, &inode, f, &a, rows, 4, &budget) == 2);
    assert(rows[0].extent.logical == 68 * PAGE_SIZE && rows[0].extent.length == PAGE_SIZE);
    e = rows[1].extent;
    assert(e.logical == 129 * PAGE_SIZE && e.length == 2 * PAGE_SIZE);
    assert(indexed_validate(&c, &inode, f, &e, 1));
    e.length += PAGE_SIZE; /* Registered but not wholly below EOF. */
    assert(!indexed_validate(&c, &inode, f, &e, 1));
    e = rows[1].extent;
    e.generation++;
    assert(!indexed_validate(&c, &inode, f, &e, 1));
    e = rows[1].extent;
    e.binding++;
    assert(!indexed_validate(&c, &inode, f, &e, 1));
    e = rows[1].extent;
    e.offset += PAGE_SIZE;
    assert(!indexed_validate(&c, &inode, f, &e, 1));
    e.offset = U64_MAX - PAGE_SIZE + 1;
    assert(!indexed_validate(&c, &inode, f, &e, 1));
    e = (struct idax_extent){0, 9 * PAGE_SIZE, 2 * PAGE_SIZE, 3, 7};
    assert(!indexed_validate(&c, &inode, f, &e, 1)); /* Page 1 was never changed. */

    handoff_invalidate(&inode);
    assert(!b->files.rb_node && !b->recent && !b->bytes && !journal_counts[J_BYTES]);
    assert(journal_counts[J_INVALID] == 1);
    ram_pages = 1;
    indexed_record(&c, &inode, 70, 70);
    assert(!b->recent && journal_counts[J_MISSED] == 1);
    ram_pages = 1024;
    indexed_record(&c, &inode, 70, 70);
    i = 0;
    assert(indexed_next(b->recent, &i, far+1) == 1 && i == 70);
    inode.i_generation++;
    indexed_record(&c, &inode, 71, 71);
    assert(journal_counts[J_MISSED] == 2);
    inode.i_generation--;
    handoff_invalidate(&inode);
    inode.i_mapping->native = false;
    indexed_record(&c, &inode, 0, 1);
    assert(!b->recent && !b->bytes && journal_counts[J_MISSED] == 3);
    inode.i_mapping->native = true;
    check_removal(&c, &inode);
    check_budget(&c, &inode);
    assert(check_install(0) == 1 && check_install(2) == 1 && check_install(HANDOFF_INDEXED) == 0);
    return 0;
}
"""


def test_indexed_bitmap():
    handoff = (DRIVER / "native_handoff.inc").read_text()
    candidates = (DRIVER / "native_candidates.inc").read_text()
    catalog = (DRIVER / "native_catalog.inc").read_text()
    cache = (DRIVER / "native_cache.c").read_text()
    source = "".join([
        STUBS,
        fragment(handoff, "#define HANDOFF_MAX_BYTES", "/* Older guest trees"),
        fragment(handoff, "enum { J_UNIQUE", "static bool indexed_handoff("),
        fragment(catalog, "struct handoff_batch {", "struct native_catalog {"),
        INODE,
        function(handoff, "static bool indexed_handoff("),
        function(handoff, "static void *handoff_alloc("),
        fragment(handoff, "static struct handoff_file *handoff_file_get(", "static struct handoff_page *handoff_slot("),
        function(handoff, "static void indexed_record("),
        function(handoff, "void idax_handoff_removed("),
        function(handoff, "static void handoff_invalidate("),
        function(candidates, "static struct handoff_window *handoff_next_window("),
        function(candidates, "static unsigned int indexed_next("),
        function(candidates, "static unsigned int indexed_collect("),
        function(candidates, "static bool indexed_validate("),
        INSTALL.replace("/* INSTALL_LOOP */", fragment(cache, "a.installed = 0;", "unlock_mapping:")),
        CASES,
    ])
    with TemporaryDirectory() as tmp:
        binary = Path(tmp) / "bitmap"
        subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Werror", "-O2", "-I", DRIVER,
                        "-x", "c", "-", "-o", binary], input=source, text=True, check=True)
        subprocess.run([binary], cwd=tmp, check=True, timeout=5)
