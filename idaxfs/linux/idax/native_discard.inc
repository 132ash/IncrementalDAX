// SPDX-License-Identifier: GPL-2.0-only
/*
 * Targeted disposal of replaced, already clean folios. This is a
 * synchronous operation on the calling vCPU, never an asynchronous queue.
 * The VM must finish (or cancel and drain) every discard before returning
 * from the MMIO exit, even on an error. Until then the allocator cannot see
 * any page in this batch. A positive reply is not permission to elide a RAM
 * record: the VMM still checks every GPA on the final pause barrier.
 */
#define DISCARD_PAGES 1024
#define DISCARD_RANGES 252
#define DISCARD_SAMPLES 32768

static bool discard_handoff, discard_reuse, discard_timeout;
module_param(discard_handoff, bool, 0600);
module_param(discard_reuse, bool, 0600);
module_param(discard_timeout, bool, 0600);

enum {
    DC_REMOVED, DC_INSTALLED, DC_ELIGIBLE, DC_SENT, DC_ACKED, DC_BUSY,
    DC_ALLOC_FAILED, DC_FAILED, DC_TIMEOUTS, DC_RANGES, DC_CALLS,
    DC_TLB_NS, DC_WAIT_NS, DC_HOST_NS, DC_HELD, DC_PEAK_HELD,
    DC_SENTINELS, DC_VERIFIED, DC_BAD_SENTINEL, DC_SAMPLES, DC_LOST, DC_COUNT
};
static atomic64_t discard_stats[DC_COUNT];
static int discard_counts_get(char *buf, const struct kernel_param *kp)
{
    int len = 0;
    unsigned int n;
    for (n = 0; n < DC_COUNT; n++)
        len += sysfs_emit_at(buf, len, "%s%lld", n ? " " : "", atomic64_read(&discard_stats[n]));
    return len + sysfs_emit_at(buf, len, "\n");
}
static const struct kernel_param_ops discard_counts_ops = { .get = discard_counts_get };
module_param_cb(discard_counts, &discard_counts_ops, NULL, 0444);

/* Root-only diagnostic rows, fixed little-endian x86 ABI. One frozen
 * generation at a time. Restoring a snapshot preserves its rows until the
 * next writer barrier, including cuts with no handoff RPC at all. */
struct discard_row {
    u64 epoch, ino, igen, logical, gpa, binding, generation, offset;
    u64 sector, flags, error, ordinal;
    u8 digest[SHA256_DIGEST_SIZE];
};
static_assert(sizeof(struct discard_row) == 128);
enum {
    DR_REMOVED = 1, DR_INSTALLED = 2, DR_ELIGIBLE = 4, DR_SENT = 8,
    DR_ACKED = 16, DR_REUSED = 32, DR_VERIFIED = 64,
    DR_WRITEBACK_HINT = 128, DR_BEFORE_SYNC = 256,
};
static DEFINE_MUTEX(discard_lock);
static struct discard_row *discard_rows;
static unsigned int discard_sample;
static u64 discard_ordinal;

static ssize_t discard_read(struct file *file, char __user *buf, size_t count, loff_t *pos)
{
    ssize_t ret;
    mutex_lock(&discard_lock);
    ret = simple_read_from_buffer(buf, count, pos, discard_rows,
        atomic64_read(&discard_stats[DC_SAMPLES]) * sizeof(*discard_rows));
    mutex_unlock(&discard_lock);
    return ret;
}

static const struct proc_ops discard_proc_ops = {
    .proc_read = discard_read,
    .proc_lseek = default_llseek,
};

static int discard_sample_set(const char *value, const struct kernel_param *kp)
{
    static struct proc_dir_entry *entry;
    unsigned int period;
    int ret = 0;
    if (kstrtouint(value, 0, &period)) return -EINVAL;
    if (period && (!IS_BUILTIN(CONFIG_CRYPTO_LIB_SHA256) ||
                   !IS_ENABLED(CONFIG_PROC_FS) || !READ_ONCE(handoff_supported)))
        return -EOPNOTSUPP;
    mutex_lock(&discard_lock);
    if (period && !entry)
        entry = proc_create("idax_discard", 0400, NULL, &discard_proc_ops);
    if (period && entry && !discard_rows)
        discard_rows = kvcalloc(DISCARD_SAMPLES, sizeof(*discard_rows), GFP_KERNEL);
    if (period && !discard_rows) ret = -ENOMEM;
    else {
        WRITE_ONCE(discard_sample, period);
        if (!period) {
            atomic64_set(&discard_stats[DC_SAMPLES], 0);
            kvfree(discard_rows);
            discard_rows = NULL;
        }
    }
    mutex_unlock(&discard_lock);
    return ret;
}
static const struct kernel_param_ops discard_sample_ops = {
    .get = param_get_uint, .set = discard_sample_set,
};
module_param_cb(discard_sample, &discard_sample_ops, &discard_sample, 0600);

static void discard_reset(void)
{
    if (!READ_ONCE(discard_sample)) return;
    mutex_lock(&discard_lock);
    discard_ordinal = 0;
    atomic64_set(&discard_stats[DC_SAMPLES], 0);
    mutex_unlock(&discard_lock);
}

struct discard_item {
    struct page *page;
    struct discard_row *row;
    unsigned int range;
};

struct discard_batch {
    struct native_catalog *catalog;
    struct discard_item *items;
    struct discard_row *rows[64];
    unsigned int count;
    u64 epoch;
    __le64 *wire;
    dma_addr_t dma;
    bool enabled, reuse, timeout;
};

/* Test-only reuse: retain one acknowledged page per cut as ordinary private
 * guest data across pause. Never return a page whose reference we transferred
 * to this guard until thaw (or catalog destruction). */
static void discard_guard_release(struct native_catalog *c)
{
    struct page *page;
    if (!READ_ONCE(c->discard_guard)) return;
    mutex_lock(&discard_lock);
    page = c->discard_guard;
    if (page) {
        if (memchr_inv(page_address(page), 0xa5, PAGE_SIZE))
            atomic64_inc(&discard_stats[DC_BAD_SENTINEL]);
        else {
            unsigned int n = c->discard_guard_index;
            atomic64_inc(&discard_stats[DC_VERIFIED]);
            if (n < atomic64_read(&discard_stats[DC_SAMPLES]) &&
                discard_rows[n].gpa == page_to_phys(page) &&
                (discard_rows[n].flags & DR_REUSED))
                discard_rows[n].flags |= DR_VERIFIED;
        }
        WRITE_ONCE(c->discard_guard, NULL);
        put_page(page);
        atomic64_dec(&discard_stats[DC_HELD]);
    }
    mutex_unlock(&discard_lock);
}

static int discard_compare(const void *a, const void *b)
{
    const struct discard_item *left = a, *right = b;
    unsigned long x = page_to_pfn(left->page), y = page_to_pfn(right->page);
    return (x > y) - (x < y);
}

static bool discard_success(__le64 *wire, unsigned int range)
{
    return le64_to_cpu(wire[4 + range / 64]) & BIT_ULL(range % 64);
}

/* Each success bit certifies a complete range. Count a partial failure as
 * unconfirmed unless the range receipt and aggregate count agree. */
static void discard_notify(struct discard_batch *batch, unsigned int start,
                           unsigned int end, unsigned int ranges)
{
    struct native_catalog *c = batch->catalog;
    struct idax_device *d = c->dev;
    __le64 *wire = batch->wire;
    unsigned int i, pages = 0, confirmed = 0;
    u64 tick, error;
    bool valid;
    wire[0] = cpu_to_le64(ranges);
    wire[1] = cpu_to_le64(batch->timeout ? ETIMEDOUT : EIO);
    memset(&wire[2], 0, 6 * sizeof(*wire));
    tick = ktime_get_ns();
    /* This register returns only via DMA, leaving binding state alone. */
    dma_wmb();
    writeq(batch->dma, d->control + IDAX_REG_DISCARD);
    dma_rmb();
    atomic64_add(ktime_get_ns() - tick, &discard_stats[DC_WAIT_NS]);
    atomic64_add(le64_to_cpu(wire[3]), &discard_stats[DC_HOST_NS]);
    atomic64_inc(&discard_stats[DC_CALLS]);
    atomic64_add(ranges, &discard_stats[DC_RANGES]);
    for (i = start; i < end; i++) {
        unsigned int range = batch->items[i].range;
        if (range == UINT_MAX) continue;
        pages++;
        confirmed += discard_success(wire, range);
    }
    error = le64_to_cpu(wire[1]);
    valid = le64_to_cpu(wire[0]) == ranges && confirmed == le64_to_cpu(wire[2]) &&
        (error || confirmed == pages) && (!batch->timeout || !confirmed);
    if (!valid) { error = EPROTO; confirmed = 0; }
    atomic64_add(pages, &discard_stats[DC_SENT]);
    atomic64_add(confirmed, &discard_stats[DC_ACKED]);
    atomic64_add(pages - confirmed, &discard_stats[DC_FAILED]);
    if (error == ETIMEDOUT) atomic64_add(pages - confirmed, &discard_stats[DC_TIMEOUTS]);
    for (i = start; i < end; i++) {
        struct discard_item *item = &batch->items[i];
        struct discard_row *row = item->row;
        if (item->range == UINT_MAX || !row) continue;
        row->flags |= DR_SENT;
        if (!valid || !discard_success(wire, item->range)) {
            row->error = error;
            continue;
        }
        row->flags |= DR_ACKED;
        if (batch->reuse && !c->discard_guard) {
            memset(page_address(item->page), 0xa5, PAGE_SIZE);
            WRITE_ONCE(c->discard_guard, item->page);
            c->discard_guard_index = row - discard_rows;
            row->flags |= DR_REUSED;
            atomic64_inc(&discard_stats[DC_SENTINELS]);
        }
    }
}

/* Only mapping-less, locked order-0 pages still owned exclusively by this
 * batch can be reported. The global shootdown precedes the reference check
 * (also excludes speculative fast-GUP walks of a replaced PTE on x86).
 * The file cache no longer exposes this page; no new file lookup can pin it.
 * Private COW pages are never on this list. */
static bool discard_exclusive(struct page *page)
{
    struct folio *folio = page_folio(page);
    if (!folio_trylock(folio)) return false;
    if (folio_ref_count(folio) == 1 && !folio->mapping && !folio_order(folio) &&
        !folio_mapped(folio) && !folio_maybe_dma_pinned(folio) &&
        !folio_test_mlocked(folio) && !folio_test_private(folio) &&
        !folio_test_writeback(folio) && !folio_test_dirty(folio) &&
        !folio_test_hwpoison(folio))
        return true;
    folio_unlock(folio);
    return false;
}

static void discard_drain(struct discard_batch *batch)
{
    unsigned int i, ranges = 0, start = 0;
    __le64 *wire = batch->wire;
    u64 tick;
    if (!batch->count) return;
    tick = ktime_get_ns();
    flush_tlb_all();
    atomic64_add(ktime_get_ns() - tick, &discard_stats[DC_TLB_NS]);
    sort(batch->items, batch->count, sizeof(*batch->items), discard_compare, NULL);
    for (i = 0; i < batch->count; i++) {
        struct discard_item *item = &batch->items[i];
        u64 gpa = page_to_phys(item->page);
        if (!discard_exclusive(item->page)) {
            item->range = UINT_MAX;
            if (item->row) item->row->error = EBUSY;
            atomic64_inc(&discard_stats[DC_BUSY]);
            continue;
        }
        if (item->row) item->row->flags |= DR_ELIGIBLE;
        atomic64_inc(&discard_stats[DC_ELIGIBLE]);
        if (ranges && le64_to_cpu(wire[6 + 2*ranges]) +
                      le64_to_cpu(wire[7 + 2*ranges]) == gpa) {
            wire[7 + 2*ranges] += cpu_to_le64(PAGE_SIZE);
        } else {
            if (ranges == DISCARD_RANGES) {
                discard_notify(batch, start, i, ranges);
                start = i;
                ranges = 0;
            }
            wire[8 + 2*ranges] = cpu_to_le64(gpa);
            wire[9 + 2*ranges] = cpu_to_le64(PAGE_SIZE);
            ranges++;
        }
        item->range = ranges - 1;
    }
    if (ranges) discard_notify(batch, start, batch->count, ranges);
    for (i = 0; i < batch->count; i++) {
        struct discard_item *item = &batch->items[i];
        if (item->range != UINT_MAX) folio_unlock(page_folio(item->page));
        if (batch->catalog->discard_guard != item->page) {
            put_page(item->page);
            atomic64_dec(&discard_stats[DC_HELD]);
        }
    }
    batch->count = 0;
}

static struct discard_batch *discard_begin(struct discard_batch *batch,
        struct native_catalog *c, u64 epoch)
{
    struct idax_device *d = c->dev;
    /* Only the diagnostic sample needs a versioned W journal. */
    if (!READ_ONCE(discard_handoff) &&
        !(READ_ONCE(handoff_mode) == 2 && READ_ONCE(discard_sample))) return NULL;
    mutex_lock(&discard_lock);
    *batch = (struct discard_batch){ .catalog = c, .epoch = epoch,
        .enabled = READ_ONCE(discard_handoff),
        .reuse = READ_ONCE(handoff_mode) == 2 && discard_sample == 1 && READ_ONCE(discard_reuse),
        .timeout = READ_ONCE(handoff_mode) == 2 && discard_sample == 1 && READ_ONCE(discard_timeout) };
    if (!batch->enabled) return batch;
    batch->items = kvmalloc_array(DISCARD_PAGES, sizeof(*batch->items), GFP_NOFS);
    if (batch->items)
        batch->wire = dma_alloc_coherent(&d->pci->dev, PAGE_SIZE, &batch->dma, GFP_KERNEL);
    return batch;
}

static void discard_end(struct discard_batch *batch)
{
    struct idax_device *d;
    if (!batch) return;
    d = batch->catalog->dev;
    discard_drain(batch);
    if (batch->wire)
        dma_free_coherent(&d->pci->dev, PAGE_SIZE, batch->wire, batch->dma);
    kvfree(batch->items);
    mutex_unlock(&discard_lock);
}

static void discard_reserve(struct discard_batch *batch, unsigned int count)
{
    if (batch->count + count > DISCARD_PAGES) discard_drain(batch);
}

static void discard_removed(struct discard_batch *batch, struct inode *inode,
        struct native_source *source, struct page *page, pgoff_t index, unsigned int n)
{
    struct discard_row *row = NULL;
    u64 ordinal = discard_ordinal++;
    atomic64_inc(&discard_stats[DC_REMOVED]);
    if (READ_ONCE(handoff_mode) == 2 && discard_sample && !(ordinal % discard_sample)) {
        struct native_catalog *c = batch->catalog;
        struct handoff_file *f;
        struct handoff_page *slot;
        u64 logical = (u64)index << PAGE_SHIFT;
        unsigned int i = atomic64_read(&discard_stats[DC_SAMPLES]);
        if (i >= DISCARD_SAMPLES) {
            atomic64_inc(&discard_stats[DC_LOST]);
            goto done;
        }
        row = &discard_rows[i];
        *row = (struct discard_row){ .epoch = batch->epoch,
            .ino = inode->i_ino, .igen = inode->i_generation, .logical = logical,
            .gpa = page_to_phys(page), .binding = source->extent.binding,
            .generation = source->extent.generation,
            .offset = source->extent.offset + logical - source->extent.logical,
            .sector = U64_MAX, .flags = DR_REMOVED, .ordinal = ordinal };
        mutex_lock(&c->lock);
        f = handoff_file_get(&c->sealed, inode, false);
        slot = handoff_slot(&c->sealed, f, index, false, NULL);
        if (slot && c->sealed.epoch == batch->epoch && slot->binding == source->binding &&
            slot->offset == row->offset) {
            row->sector = slot->physical >> 9;
            if (slot->ready && !slot->inflight && !slot->mapped_write) {
                row->flags |= DR_WRITEBACK_HINT;
                if (slot->completion && slot->completion <= c->sealed.before_freeze)
                    row->flags |= DR_BEFORE_SYNC;
            }
        }
        mutex_unlock(&c->lock);
        if (IS_BUILTIN(CONFIG_CRYPTO_LIB_SHA256))
            sha256(page_address(page), PAGE_SIZE, row->digest);
        atomic64_inc(&discard_stats[DC_SAMPLES]);
    }
done:
    batch->rows[n] = row;
    if (batch->wire) {
        s64 held = atomic64_inc_return(&discard_stats[DC_HELD]);
        if (held > atomic64_read(&discard_stats[DC_PEAK_HELD]))
            atomic64_set(&discard_stats[DC_PEAK_HELD], held);
    } else {
        if (batch->enabled) {
            atomic64_inc(&discard_stats[DC_ALLOC_FAILED]);
            if (row) row->error = ENOMEM;
        }
        /* Probe-only W follows the original immediate put_page path. */
        put_page(page);
    }
}

/* entry_install_run publishes in logical order, including a possible
 * successful prefix on allocation error. Never report the failed suffix. */
static void discard_finish(struct discard_batch *batch, struct page **old,
                           unsigned int count, u64 installed)
{
    unsigned int n;
    atomic64_add(installed, &discard_stats[DC_INSTALLED]);
    for (n = 0; n < count; n++) {
        struct discard_row *row;
        if (!old[n]) continue;
        row = batch->rows[n];
        if (!installed) {
            if (row) row->error = ECANCELED;
            if (batch->wire) {
                put_page(old[n]);
                atomic64_dec(&discard_stats[DC_HELD]);
            }
            continue;
        }
        installed--;
        if (row) row->flags |= DR_INSTALLED;
        if (batch->wire)
            batch->items[batch->count++] = (struct discard_item){.page = old[n], .row = row};
    }
}
