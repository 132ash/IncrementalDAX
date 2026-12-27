// SPDX-License-Identifier: GPL-2.0-only
/* Buffered write journal. File membership is mount/epoch-local. The RB trees
 * contain only changed inodes and touched windows. The journal inlines two
 * page descriptors, the index inlines one 64-page bitmap. No inode,
 * folio, or binding reference is retained here. End-I/O takes just the short
 * IRQ-safe log lock. A frozen batch is read under the catalog mutex. */
#define HANDOFF_MAX_BYTES SZ_16M
#define HANDOFF_WINDOW 64
#define HANDOFF_INDEXED 3
struct handoff_page {
    u64 version, inflight, physical, completion;
    bool ready, mapped_write;
    /* Published only by a successful frozen resolution. The committed block
     * root owns the binding for the entire lifetime of the sealed batch. */
    struct native_binding *binding;
    u64 offset;
};

struct handoff_window {
    struct rb_node node;
    pgoff_t first;
    DECLARE_BITMAP(changed, HANDOFF_WINDOW);
    /* Mode 3 allocates just the header and bitmap. */
    struct handoff_page pages[];
};

struct handoff_file {
    struct rb_node node;
    unsigned long ino;
    u32 generation;
    bool invalid;
    struct rb_root windows;
    unsigned long changed;
    union {
        struct handoff_page small[2];
        struct {
            struct handoff_window *recent;
            u64 allocated;
        };
    };
};

/* Older guest trees copy the driver without the ext4 hooks. Their default
 * mode remains usable, but a partial R/W experiment must fail closed. */
static bool handoff_supported;
static unsigned int handoff_mode;

void idax_handoff_register(void)
{
    WRITE_ONCE(handoff_supported, true);
}

int idax_handoff_layout(struct inode *inode)
{
    return READ_ONCE(handoff_mode) ? idax_catalog_dirty(inode, 0, LLONG_MAX) : 0;
}

static int handoff_mode_set(const char *value, const struct kernel_param *kp)
{
    unsigned int mode;
    if (kstrtouint(value, 0, &mode) || mode > HANDOFF_INDEXED) return -EINVAL;
    if (mode && !READ_ONCE(handoff_supported)) return -EOPNOTSUPP;
    /* Never stop observing invalidations halfway through a tracked epoch. */
    if (handoff_mode && handoff_mode != mode) return -EBUSY;
    WRITE_ONCE(handoff_mode, mode);
    return 0;
}
static const struct kernel_param_ops handoff_mode_ops = {
    .get = param_get_uint, .set = handoff_mode_set,
};
module_param_cb(handoff_mode, &handoff_mode_ops, &handoff_mode, 0644);

enum { J_UNIQUE, J_REPEAT, J_INVALID, J_MISSED, J_BYTES, J_PEAK,
       J_SUBMIT, J_COMPLETE, J_REJECT, J_REUSE, J_MAP, J_LOOKUP, J_QUERY,
       J_CANDIDATE, J_RESIDENT, J_RESOLVED, J_INSTALLED, J_ERRORS, J_COUNT };
static atomic64_t journal_counts[J_COUNT];

static bool indexed_handoff(void)
{
    return READ_ONCE(handoff_mode) == HANDOFF_INDEXED;
}

static void indexed_resident(unsigned int count)
{
    atomic64_add(count, &journal_counts[J_RESIDENT]);
}

static int handoff_counts_get(char *buf, const struct kernel_param *kp)
{
    unsigned int n;
    int len = sysfs_emit(buf, "%u", READ_ONCE(handoff_mode));
    for (n = 0; n < J_COUNT; n++)
        len += sysfs_emit_at(buf, len, " %lld", atomic64_read(&journal_counts[n]));
    return len + sysfs_emit_at(buf, len, "\n");
}
static const struct kernel_param_ops handoff_counts_ops = { .get = handoff_counts_get };
module_param_cb(handoff_counts, &handoff_counts_ops, NULL, 0444);

/* Optional two-file witness, disabled on timed runs. A full table is an
 * explicit evidence failure. Never export a kernel address or a PFN. */
static unsigned long probe_data, probe_warm;
module_param(probe_data, ulong, 0600);
module_param(probe_warm, ulong, 0600);
static unsigned long probe_old_min, probe_old_max;
module_param(probe_old_min, ulong, 0600);
module_param(probe_old_max, ulong, 0600);

enum { A_OLD_QUERIES, A_DATA, A_WARM, A_DATA_ONCE, A_DATA_REPEAT,
       A_WARM_ONCE, A_WARM_REPEAT, A_OLD, A_OTHER, A_COUNT };
static atomic64_t handoff_audit[A_COUNT];
static atomic64_t before_freeze, register_ns, invalidate_ns;

static int handoff_cost_get(char *buf, const struct kernel_param *kp)
{
    return sysfs_emit(buf, "%lld %lld %lld\n", atomic64_read(&before_freeze),
                      atomic64_read(&register_ns), atomic64_read(&invalidate_ns));
}
static const struct kernel_param_ops handoff_cost_ops = { .get = handoff_cost_get };
module_param_cb(handoff_cost, &handoff_cost_ops, NULL, 0444);

static int handoff_audit_get(char *buf, const struct kernel_param *kp)
{
    unsigned int n;
    int len = 0;
    for (n = 0; n < A_COUNT; n++)
        len += sysfs_emit_at(buf, len, "%s%lld", n ? " " : "", atomic64_read(&handoff_audit[n]));
    return len + sysfs_emit_at(buf, len, "\n");
}
static const struct kernel_param_ops handoff_audit_ops = { .get = handoff_audit_get };
module_param_cb(handoff_audit, &handoff_audit_ops, NULL, 0400);

static bool handoff_old_file(unsigned long ino)
{
    return ino >= READ_ONCE(probe_old_min) && ino <= READ_ONCE(probe_old_max);
}

static void handoff_visit(unsigned long ino)
{
    if (unlikely(READ_ONCE(probe_data)) && handoff_old_file(ino))
        atomic64_inc(&handoff_audit[A_OLD_QUERIES]);
}

static void handoff_candidates(unsigned long ino, unsigned long pages)
{
    unsigned int counter;
    if (likely(!READ_ONCE(probe_data))) return;
    if (ino == READ_ONCE(probe_data)) counter = A_DATA;
    else if (ino == READ_ONCE(probe_warm)) counter = A_WARM;
    else counter = handoff_old_file(ino) ? A_OLD : A_OTHER;
    atomic64_add(pages, &handoff_audit[counter]);
}

static DEFINE_SPINLOCK(probe_lock);
static struct handoff_witness {
    unsigned long ino, index;
    u32 generation;
    u64 epoch;
    unsigned int writes, full, partial, read, copied, submitted, completed;
    unsigned int rejected, reused, installed;
    u64 sector, binding, source_generation, offset;
} witnesses[43];

static bool handoff_traced(struct inode *inode)
{
    return READ_ONCE(probe_data) && (inode->i_ino == READ_ONCE(probe_data) ||
            inode->i_ino == READ_ONCE(probe_warm)) && inode->i_sb->s_idax_catalog;
}

static struct handoff_witness *handoff_witness_get(struct inode *inode, pgoff_t index)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    unsigned int n;
    for (n = 0; n < ARRAY_SIZE(witnesses); n++) {
        struct handoff_witness *w = &witnesses[n];
        if (!w->ino) {
            w->ino = inode->i_ino; w->index = index;
            w->generation = inode->i_generation;
            w->epoch = READ_ONCE(c->epoch);
        }
        if (w->ino == inode->i_ino && w->index == index &&
            w->generation == inode->i_generation) return w;
    }
    atomic64_inc(&journal_counts[J_ERRORS]);
    return NULL;
}

#define HANDOFF_TRACE(inode, index, statement) do { \
    if (unlikely(handoff_traced(inode))) { \
        unsigned long irqflags; \
        struct handoff_witness *w; \
        spin_lock_irqsave(&probe_lock, irqflags); \
        w = handoff_witness_get(inode, index); \
        if (w) { statement; } \
        spin_unlock_irqrestore(&probe_lock, irqflags); \
    } \
} while (0)

static int handoff_probe_get(char *buf, const struct kernel_param *kp)
{
    unsigned int n;
    int len = 0;
    unsigned long flags;
    spin_lock_irqsave(&probe_lock, flags);
    for (n = 0; n < ARRAY_SIZE(witnesses) && witnesses[n].ino; n++) {
        struct handoff_witness *w = &witnesses[n];
        if (kp->arg)
            len += sysfs_emit_at(buf, len, "%lu %lu %llu %llu %llu %llu\n",
                w->ino, w->index, w->sector, w->binding, w->source_generation, w->offset);
        else
            len += sysfs_emit_at(buf, len,
                "%lu %lu %u %llu %u %u %u %u %u %u %u %u %u %u\n",
                w->ino, w->index, w->generation, w->epoch, w->writes, w->full,
                w->partial, w->read, w->copied, w->submitted, w->completed,
                w->rejected, w->reused, w->installed);
    }
    spin_unlock_irqrestore(&probe_lock, flags);
    return len;
}
static const struct kernel_param_ops handoff_probe_ops = { .get = handoff_probe_get };
module_param_cb(handoff_probe, &handoff_probe_ops, NULL, 0400);
module_param_cb(handoff_sources, &handoff_probe_ops, &probe_data, 0400);

static void *handoff_alloc(struct handoff_batch *batch, size_t size)
{
    void *ptr;
    s64 bytes, peak;
    /* Keep the legacy bound for per-page journals. The sparse index has
     * a guest-relative safety limit, including slab rounding. Missing a
     * registration leaves the ordinary RAM and demand paths intact. */
    u64 limit = READ_ONCE(handoff_mode) == HANDOFF_INDEXED ?
        (u64)totalram_pages() << (PAGE_SHIFT - 6) : HANDOFF_MAX_BYTES;
    if (batch->bytes >= limit || size > limit - batch->bytes) return NULL;
    ptr = kzalloc(size, GFP_NOWAIT | __GFP_NOWARN);
    if (!ptr) return NULL;
    size = ksize(ptr);
    if (size > limit - batch->bytes) { kfree(ptr); return NULL; }
    batch->bytes += size;
    bytes = atomic64_add_return(size, &journal_counts[J_BYTES]);
    peak = atomic64_read(&journal_counts[J_PEAK]);
    while (bytes > peak && !atomic64_try_cmpxchg(&journal_counts[J_PEAK], &peak, bytes))
        ;
    return ptr;
}

static void handoff_free_file(struct handoff_file *f)
{
    struct handoff_window *window, *next;
    rbtree_postorder_for_each_entry_safe(window, next, &f->windows, node)
        kfree(window);
    kfree(f);
}

static void handoff_retire(struct handoff_batch *batch)
{
    struct handoff_file *f, *tmp;
    rbtree_postorder_for_each_entry_safe(f, tmp, &batch->files, node)
        handoff_free_file(f);
    atomic64_sub(batch->bytes, &journal_counts[J_BYTES]);
    *batch = (struct handoff_batch){};
}

static void handoff_rotate(struct native_catalog *c)
{
    lockdep_assert_held(&c->lock);
    handoff_retire(&c->sealed);
    spin_lock_irq(&c->journal_lock);
    atomic64_add(c->journal.before_freeze, &before_freeze);
    c->sealed = c->journal;
    c->sealed.epoch = c->epoch;
    c->journal = (struct handoff_batch){};
    spin_unlock_irq(&c->journal_lock);
}

static struct handoff_file *handoff_file_get(struct handoff_batch *batch,
                                              struct inode *inode, bool create)
{
    struct rb_node **link = &batch->files.rb_node, *parent = NULL;
    struct handoff_file *f;
    while (*link) {
        parent = *link;
        f = rb_entry(parent, struct handoff_file, node);
        if (inode->i_ino < f->ino) link = &parent->rb_left;
        else if (inode->i_ino > f->ino) link = &parent->rb_right;
        else return !f->invalid && inode->i_generation == f->generation ? f : NULL;
    }
    if (!create) return NULL;
    f = handoff_alloc(batch, sizeof(*f));
    if (!f) return NULL;
    f->ino = inode->i_ino;
    f->generation = inode->i_generation;
    rb_link_node(&f->node, parent, link);
    rb_insert_color(&f->node, &batch->files);
    return f;
}

static struct handoff_window *handoff_window_get(struct handoff_batch *batch,
        struct handoff_file *f, pgoff_t first, bool create, bool indexed)
{
    struct rb_node **link, *parent = NULL;
    struct handoff_window *window;
    link = &f->windows.rb_node;
    while (*link) {
        parent = *link;
        window = rb_entry(parent, struct handoff_window, node);
        if (first < window->first) link = &parent->rb_left;
        else if (first > window->first) link = &parent->rb_right;
        else return window;
    }
    if (!create) return NULL;
    window = handoff_alloc(batch, struct_size(window, pages, indexed ? 0 : HANDOFF_WINDOW));
    if (!window) return NULL;
    window->first = first;
    if (indexed) f->allocated += ksize(window);
    rb_link_node(&window->node, parent, link);
    rb_insert_color(&window->node, &f->windows);
    return window;
}

static struct handoff_page *handoff_slot(struct handoff_batch *batch, struct handoff_file *f,
        pgoff_t index, bool create, unsigned long **bits)
{
    struct handoff_window *window;
    pgoff_t first = round_down(index, HANDOFF_WINDOW);
    if (!f || READ_ONCE(handoff_mode) == HANDOFF_INDEXED) return NULL;
    if (index < ARRAY_SIZE(f->small)) {
        if (bits) *bits = &f->changed;
        return &f->small[index];
    }
    window = handoff_window_get(batch, f, first, create, false);
    if (!window) return NULL;
    if (bits) *bits = window->changed;
    return &window->pages[index - first];
}

/* Successful buffered writes and writable faults only. Remember coordinates,
 * never a page pointer or an extent that could change before freeze. */
static void indexed_record(struct native_catalog *c, struct inode *inode,
                           pgoff_t index, pgoff_t last)
{
    struct handoff_batch *batch = &c->journal;
    struct handoff_file *f;
    unsigned long *bits;
    if (!mapping_idax_native(inode->i_mapping)) {
        atomic64_inc(&journal_counts[J_MISSED]);
        return;
    }
    spin_lock_irq(&c->journal_lock);
    f = batch->recent;
    if (!f || f->ino != inode->i_ino || f->generation != inode->i_generation) {
        f = handoff_file_get(batch, inode, true);
        if (!f) goto missed;
        if (!f->allocated) f->allocated = ksize(f);
        batch->recent = f;
    }
    for (; index <= last; index++) {
        bits = &f->changed;
        if (index >= HANDOFF_WINDOW) {
            pgoff_t first = round_down(index, HANDOFF_WINDOW);
            if (!f->recent || f->recent->first != first)
                f->recent = handoff_window_get(batch, f, first, true, true);
            if (!f->recent) goto missed;
            bits = f->recent->changed;
        }
        atomic64_inc(&journal_counts[__test_and_set_bit(index % HANDOFF_WINDOW, bits) ?
                                     J_REPEAT : J_UNIQUE]);
    }
    spin_unlock_irq(&c->journal_lock);
    return;
missed:
    atomic64_inc(&journal_counts[J_MISSED]);
    spin_unlock_irq(&c->journal_lock);
}

/* Called under the filemap lock, including batch deletion. Never consult
 * c->sealed: removal during installation must not mutate the frozen query.
 * Reclaim can only remove a hint. A later write can add the bit again. */
void idax_handoff_removed(struct address_space *mapping, pgoff_t index, unsigned int count)
{
    struct inode *inode = mapping->host;
    struct native_catalog *c;
    struct handoff_batch *batch;
    struct handoff_file *f;
    unsigned long flags;
    u64 freed = 0;

    if (READ_ONCE(handoff_mode) != HANDOFF_INDEXED || !inode) return;
    c = READ_ONCE(inode->i_sb->s_idax_catalog);
    if (!c || !READ_ONCE(c->journal.files.rb_node)) return;
    batch = &c->journal;
    spin_lock_irqsave(&c->journal_lock, flags);
    f = handoff_file_get(batch, inode, false);
    if (!f) goto out;
    for (; count; count--, index++) {
        struct handoff_window *w = NULL;
        unsigned long *bits = &f->changed;
        if (index >= HANDOFF_WINDOW) {
            pgoff_t first = round_down(index, HANDOFF_WINDOW);
            w = handoff_window_get(batch, f, first, false, true);
            if (!w) continue;
            bits = w->changed;
        }
        if (!__test_and_clear_bit(index % HANDOFF_WINDOW, bits)) continue;
        atomic64_inc(&journal_counts[J_REJECT]);
        if (w && !*bits) {
            rb_erase(&w->node, &f->windows);
            if (f->recent == w) f->recent = NULL;
            freed += ksize(w);
            kfree(w);
        }
    }
    f->allocated -= freed;
    if (!f->changed && !f->windows.rb_node) {
        rb_erase(&f->node, &batch->files);
        if (batch->recent == f) batch->recent = NULL;
        freed += f->allocated;
        kfree(f);
    }
    if (freed) {
        batch->bytes -= freed;
        atomic64_sub(freed, &journal_counts[J_BYTES]);
    }
out:
    spin_unlock_irqrestore(&c->journal_lock, flags);
}

static void handoff_invalidate(struct inode *inode)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct handoff_file *f;
    u64 start;
    if (!READ_ONCE(handoff_mode) || !c) return;
    start = ktime_get_ns();
    spin_lock_irq(&c->journal_lock);
    f = handoff_file_get(&c->journal, inode, false);
    if (f && READ_ONCE(handoff_mode) == HANDOFF_INDEXED) {
        /* Discard invalidated ranges, then allow a rewrite this epoch. */
        rb_erase(&f->node, &c->journal.files);
        if (c->journal.recent == f) c->journal.recent = NULL;
        c->journal.bytes -= f->allocated;
        spin_unlock_irq(&c->journal_lock);
        atomic64_sub(f->allocated, &journal_counts[J_BYTES]);
        atomic64_inc(&journal_counts[J_INVALID]);
        handoff_free_file(f);
        atomic64_add(ktime_get_ns() - start, &invalidate_ns);
        return;
    }
    if (f) {
        f->invalid = true;
        atomic64_inc(&journal_counts[J_INVALID]);
    }
    spin_unlock_irq(&c->journal_lock);
    atomic64_add(ktime_get_ns() - start, &invalidate_ns);
}

/* Called after write_begin while the ordinary folio is locked, before the
 * copy. Reserve a version before a bio can observe new bytes. A failed
 * write_end leaves the changed bitmap untouched and old hints invalid. */
static void handoff_prepare(struct inode *inode, pgoff_t index, bool mapped)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct handoff_file *f;
    struct handoff_page *page;
    unsigned long *bits;
    u64 start;
    if (!READ_ONCE(handoff_mode) || !c || !READ_ONCE(c->block) ||
        !S_ISREG(inode->i_mode)) return;
    if (READ_ONCE(handoff_mode) == HANDOFF_INDEXED) {
        if (mapped) indexed_record(c, inode, index, index);
        return;
    }
    start = ktime_get_ns();
    spin_lock_irq(&c->journal_lock);
    f = handoff_file_get(&c->journal, inode, true);
    page = handoff_slot(&c->journal, f, index, true, &bits);
    if (!page) {
        atomic64_inc(&journal_counts[J_MISSED]);
        goto out;
    }
    if (page->ready || page->inflight) {
        atomic64_inc(&journal_counts[J_REJECT]);
        HANDOFF_TRACE(inode, index, w->rejected++);
    }
    page->ready = false;
    page->inflight = 0;
    if (!++page->version) { f->invalid = true; goto out; }
    if (mapped) {
        page->mapped_write = true;
        if (!__test_and_set_bit(index % HANDOFF_WINDOW, bits))
            atomic64_inc(&journal_counts[J_UNIQUE]);
    }
out:
    spin_unlock_irq(&c->journal_lock);
    atomic64_add(ktime_get_ns() - start, &register_ns);
}

void idax_handoff_mkwrite(struct inode *inode, pgoff_t index)
{
    handoff_prepare(inode, index, true);
}

static void handoff_written(struct inode *inode, loff_t pos, int ret, bool full)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    pgoff_t index = pos >> PAGE_SHIFT;
    u64 start;
    if (ret <= 0 || !c) return;
    HANDOFF_TRACE(inode, index,
        w->epoch = READ_ONCE(c->epoch);
        w->writes++; w->full += full && ret == PAGE_SIZE;
        w->partial += ret < PAGE_SIZE || offset_in_page(pos);
    );
    if (!READ_ONCE(handoff_mode) || !READ_ONCE(c->block)) return;
    if (READ_ONCE(handoff_mode) == HANDOFF_INDEXED) {
        indexed_record(c, inode, index, (pos + ret - 1) >> PAGE_SHIFT);
        return;
    }
    start = ktime_get_ns();
    spin_lock_irq(&c->journal_lock);
    for (; index <= (pos + ret - 1) >> PAGE_SHIFT; index++) {
        struct handoff_file *f = handoff_file_get(&c->journal, inode, false);
        unsigned long *bits;
        struct handoff_page *page = handoff_slot(&c->journal, f, index, false, &bits);
        if (page && page->version) {
            bool repeat = __test_and_set_bit(index % HANDOFF_WINDOW, bits);
            atomic64_inc(&journal_counts[repeat ? J_REPEAT : J_UNIQUE]);
            if (unlikely(handoff_traced(inode))) {
                unsigned int counter = inode->i_ino == READ_ONCE(probe_data) ?
                    A_DATA_ONCE : A_WARM_ONCE;
                atomic64_inc(&handoff_audit[counter + repeat]);
            }
        }
    }
    spin_unlock_irq(&c->journal_lock);
    atomic64_add(ktime_get_ns() - start, &register_ns);
}

/* Ext4 serializes writeback per folio. For one 4 KiB buffer the pair
 * (folio under writeback, file index) admits at most one outstanding bio.
 * A re-dirty before completion clears inflight; the next submission cannot
 * start until the previous completion drops PG_writeback. */
void idax_handoff_submit(struct folio *folio, u64 block)
{
    struct inode *inode = folio->mapping->host;
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct handoff_file *f;
    struct handoff_page *page;
    if (!c) return;
    HANDOFF_TRACE(inode, folio->index, w->submitted++; w->sector = block << (PAGE_SHIFT - 9));
    if (READ_ONCE(handoff_mode) != 2) return;
    spin_lock_irq(&c->journal_lock);
    f = handoff_file_get(&c->journal, inode, false);
    page = handoff_slot(&c->journal, f, folio->index, false, NULL);
    if (page && page->version && !page->mapped_write) {
        page->physical = block << PAGE_SHIFT;
        page->inflight = page->version;
        page->ready = false;
        atomic64_inc(&journal_counts[J_SUBMIT]);
    }
    spin_unlock_irq(&c->journal_lock);
}

void idax_handoff_complete(struct folio *folio, bool success)
{
    struct inode *inode = folio->mapping->host;
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct handoff_file *f;
    struct handoff_page *page;
    unsigned long flags;
    if (!c) return;
    HANDOFF_TRACE(inode, folio->index, w->completed += success);
    if (READ_ONCE(handoff_mode) != 2) return;
    spin_lock_irqsave(&c->journal_lock, flags);
    f = handoff_file_get(&c->journal, inode, false);
    page = handoff_slot(&c->journal, f, folio->index, false, NULL);
    if (page && page->inflight) {
        page->ready = success && page->version == page->inflight && !folio_test_dirty(folio);
        page->inflight = 0;
        if (page->ready) page->completion = ++c->journal.completed;
        atomic64_inc(&journal_counts[page->ready ? J_COMPLETE : J_REJECT]);
    }
    spin_unlock_irqrestore(&c->journal_lock, flags);
}

void idax_handoff_old_read(struct folio *folio, unsigned int bytes)
{
    HANDOFF_TRACE(folio->mapping->host, folio->index, w->read += bytes);
}

static void handoff_copied(struct inode *inode, pgoff_t index)
{
    HANDOFF_TRACE(inode, index, w->copied += PAGE_SIZE);
}

static void handoff_installed(struct inode *inode, struct native_source *source,
                              pgoff_t index, unsigned int count)
{
    unsigned int n;
    if (READ_ONCE(handoff_mode))
        atomic64_add(count, &journal_counts[J_INSTALLED]);
    if (!handoff_traced(inode)) return;
    for (n = 0; n < count; n++)
        HANDOFF_TRACE(inode, index + n,
            w->installed++;
            w->binding = source->extent.binding;
            w->source_generation = source->extent.generation;
            w->offset = source->extent.offset + ((index + n) << PAGE_SHIFT) - source->extent.logical;
        );
}

/* Snapshot a running count under the end-I/O lock. A failed freeze can
 * retry without double charging: only a committed rotation consumes it. */
void idax_handoff_presync(struct super_block *sb)
{
    struct native_catalog *c = sb->s_idax_catalog;
    if (READ_ONCE(handoff_mode) != 2 || !c) return;
    discard_reset();
    spin_lock_irq(&c->journal_lock);
    c->journal.before_freeze = c->journal.completed;
    spin_unlock_irq(&c->journal_lock);
}

void idax_handoff_thaw(struct super_block *sb)
{
    struct native_catalog *c = sb->s_idax_catalog;
    if (!READ_ONCE(handoff_mode) || !c) return;
    discard_guard_release(c);
    mutex_lock(&c->lock);
    handoff_retire(&c->sealed);
    mutex_unlock(&c->lock);
}
