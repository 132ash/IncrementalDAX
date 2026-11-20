// SPDX-License-Identifier: GPL-2.0-only
/* Immutable XArray entries; all writable pages belong to the inode page cache. */
#include <linux/idax_native_cache.h>
#include <linux/file.h>
#include <linux/fs/super.h>
#include <linux/highmem.h>
#include <linux/uaccess.h>
#include <linux/uio.h>
#include <linux/moduleparam.h>
#include <linux/ktime.h>
#include <linux/swap.h>
#include <linux/dma-mapping.h>
#include <linux/iopoll.h>
#include "view.h"
#include "protocol.h"
#include "page_map.h"

/* Built-in file-cache integration uses the same XArray shadow-node accounting
 * as mm/truncate.c while switching an ordinary mapping to native entries. */
extern void workingset_update_node(struct xa_node *node);

static bool profile;
module_param(profile, bool, 0644);
/* Diagnostic-only clocks. Normal measurements keep profile disabled. */
static atomic64_t stats[10];
static atomic64_t handoff_stats[8];
static atomic64_t entry_bytes, source_bytes, entry_count;
enum { H_SCAN, H_KEEP_SHARED, H_PINNED, H_REGISTER_NS, H_UNMAP_NS,
       H_INVALIDATE_NS, H_INSERT_NS, H_TOTAL_NS };
enum { FULL_CALLS, COW_CALLS, PREPARE_NS, BEGIN_NS, END_NS, ALIAS_NS,
       COPY_NS, ALLOC_NS, TOTAL_NS, COW_NS };
static u64 stamp(void) { return profile ? ktime_get_ns() : 0; }
static void elapsed(unsigned n, u64 start) { if (start) atomic64_add(ktime_get_ns() - start, &stats[n]); }
static void handoff_elapsed(unsigned n, u64 start)
{
    if (start) atomic64_add(ktime_get_ns() - start, &handoff_stats[n]);
}
long idax_native_handoff_profile_ioctl(void __user *arg)
{
    struct idax_native_handoff_profile a;
    unsigned int i;
    for (i = 0; i < ARRAY_SIZE(handoff_stats); i++) a.values[i] = atomic64_read(&handoff_stats[i]);
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}
long idax_native_profile_ioctl(void __user *arg)
{
    struct idax_native_profile a;
    unsigned int i;
    for (i = 0; i < ARRAY_SIZE(stats); i++) a.values[i] = atomic64_read(&stats[i]);
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}

struct native_source {
    struct idax_device *dev;
    struct idax_extent extent;
    refcount_t refs;
    struct delayed_work release;
    bool hot;
    pgoff_t next;
    unsigned int window;
};
struct native_entry {
    refcount_t refs;
    struct mutex lock;
    struct native_source *source;
    unsigned long pfn;
    pgoff_t index;
    unsigned int order;
    bool hot;
    /* A full-page writer owns a detached order-0 entry. Its continuation
     * replaces the ready bitmap, which only belongs to shared entries. */
    union {
        struct { void *write_data; u64 started, copy_started; };
        DECLARE_FLEX_ARRAY(unsigned long, ready);
    };
};

static unsigned long entry_pfn(struct native_entry *e, pgoff_t index)
{
    return e->pfn + index - e->index;
}

static void destroy_native_retire_queue(void *queue)
{
    destroy_workqueue(queue);
}

/* Descriptor removal sleeps on memory-hotplug and RCU synchronization. A
 * single ordered queue prevents many source/map jobs from each occupying a
 * system worker while waiting for the same device locks. Create it only when
 * native sources are used; ordinary-cache-only guests need no retire worker. */
static int prepare_retire_queue(struct idax_device *d)
{
    struct workqueue_struct *queue;
    int ret;
    lockdep_assert_held(&d->lock);
    if (d->native_retire_queue) return 0;
    queue = alloc_ordered_workqueue("idax-native-retire", WQ_MEM_RECLAIM);
    if (!queue) return -ENOMEM;
    ret = devm_add_action_or_reset(&d->pci->dev, destroy_native_retire_queue, queue);
    if (ret) return ret;
    d->native_retire_queue = queue;
    return 0;
}

static void native_source_release(struct work_struct *work)
{
    struct native_source *s = container_of(to_delayed_work(work), struct native_source, release);
    /* PTEs have already been revoked. Short-term GUP may still own device
     * pages; keep the backing binding until those references also leave. */
    if (idax_pages_busy(s->dev, s->extent.offset, s->extent.length)) {
        queue_delayed_work(s->dev->native_retire_queue, &s->release, msecs_to_jiffies(20));
        return;
    }
    mutex_lock(&s->dev->lock);
    WARN_ON(idax_binding_ref(s->dev, &s->extent, false));
    mutex_unlock(&s->dev->lock);
    idax_put_pages(s->dev, s->extent.offset, s->extent.length);
    atomic64_sub(ksize(s), &source_bytes);
    kfree(s);
}

static void source_put(struct native_source *s)
{
    if (refcount_dec_and_test(&s->refs))
        queue_delayed_work(s->dev->native_retire_queue, &s->release, 0);
}
static void entry_put(struct native_entry *e)
{
    if (refcount_dec_and_test(&e->refs)) {
        source_put(e->source);
        atomic64_dec(&entry_count);
        atomic64_sub(ksize(e), &entry_bytes);
        kfree(e);
    }
}
static void *entry_value(struct native_entry *e)
{
    return xa_mk_value((unsigned long)e >> 1);
}
static struct native_entry *value_entry(void *e)
{
    return (void *)(xa_to_value(e) << 1);
}

long idax_native_mapping_stats_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_native_mapping_stats a = { .values = {
        atomic64_read(&entry_count), atomic64_read(&entry_bytes), atomic64_read(&source_bytes),
        atomic64_read(&d->native_batches), atomic64_read(&d->native_prepared),
        atomic64_read(&d->native_prefetch_bytes), atomic64_read(&d->native_prefetch_hits),
        d->native_requests ? 2 * IDAX_MAP_BYTES : 0 } };
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}

static u64 native_xarray_bytes(void *entry)
{
    struct xa_node *node;
    u64 bytes;
    unsigned int n;
    if (!xa_is_node(entry)) return 0;
    node = xa_to_node(entry);
    bytes = sizeof(*node); /* radix_tree_node slab object, not kmalloc */
    if (node->shift)
        for (n = 0; n < XA_CHUNK_SIZE; n++)
            bytes += native_xarray_bytes(rcu_dereference_raw(node->slots[n]));
    return bytes;
}

long idax_native_ranges_ioctl(void __user *arg)
{
    struct idax_native_ranges a;
    struct file *file;
    struct address_space *mapping;
    void *value;
    unsigned long index;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (a.reserved) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    mapping = file->f_mapping;
    a.ranges = a.singleton_ranges = a.range_bytes = 0;
    xa_lock_irq(&mapping->i_pages);
    a.xarray_bytes = native_xarray_bytes(rcu_dereference_raw(mapping->i_pages.xa_head));
    a.shared_pages = mapping->nr_shared;
    a.private_pages = mapping->nrpages;
    if (mapping_idax_native(mapping))
        xa_for_each(&mapping->i_pages, index, value) {
            if (!xa_is_value(value)) continue;
            a.ranges++;
            a.range_bytes += ksize(value_entry(value));
            a.singleton_ranges += !value_entry(value)->order;
        }
    xa_unlock_irq(&mapping->i_pages);
    fput(file);
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}
long idax_native_dump_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_native_dump a;
    struct idax_extent *rows;
    struct file *file;
    struct address_space *mapping;
    unsigned long index;
    unsigned int count = 0;
    void *value;
    int ret = 0;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (!a.count || a.count > 8192 || !a.flags || (a.flags & ~3ULL)) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    rows = kcalloc(a.count, sizeof(*rows), GFP_KERNEL);
    if (!rows) { fput(file); return -ENOMEM; }
    mapping = file->f_mapping;
    index = a.cursor;
    xa_lock_irq(&mapping->i_pages);
    while (count < a.count && (value = xa_find(&mapping->i_pages, &index, ULONG_MAX, XA_PRESENT))) {
        struct idax_extent row = { .logical = index << PAGE_SHIFT, .length = PAGE_SIZE,
                                   .binding = U64_MAX };
        bool emit = false;
        if (xa_is_value(value)) {
            if (mapping_idax_native(mapping)) {
                struct native_entry *e = value_entry(value);
                unsigned long begin = index - e->index, end = 1UL << e->order;
                if ((a.flags & 2) && READ_ONCE(e->hot) && !e->source->hot) {
                    begin = find_next_bit(e->ready, end, begin);
                    if (begin < end) end = find_next_zero_bit(e->ready, end, begin);
                }
                row.logical = (e->index + begin) << PAGE_SHIFT;
                row.length = (end - begin) << PAGE_SHIFT;
                row.offset = ((e->pfn + begin) << PAGE_SHIFT) - d->physical;
                row.binding = e->source->extent.binding;
                row.generation = e->source->extent.generation;
                index = e->index + end - 1;
                emit = row.length && (a.flags & 2) && READ_ONCE(e->hot);
            }
        } else {
            struct folio *folio = value;
            row.logical = folio->index << PAGE_SHIFT;
            row.length = folio_size(folio);
            index = folio->index + folio_nr_pages(folio) - 1;
            emit = a.flags & 1;
        }
        if (emit) {
            struct idax_extent *prev = count ? &rows[count - 1] : NULL;
            if (prev && prev->logical + prev->length == row.logical &&
                prev->binding == row.binding && prev->generation == row.generation &&
                (row.binding == U64_MAX || prev->offset + prev->length == row.offset))
                prev->length += row.length;
            else rows[count++] = row;
        }
        if (index++ == ULONG_MAX) break;
    }
    a.cursor = index;
    a.count = count;
    xa_unlock_irq(&mapping->i_pages);
    if (copy_to_user(u64_to_user_ptr(a.extents), rows, count * sizeof(*rows)) ||
        copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
    kfree(rows);
    fput(file);
    return ret;
}

static struct native_entry *entry_get(struct address_space *mapping, pgoff_t index)
{
    struct native_entry *e = NULL;
    void *value;
    if (!READ_ONCE(mapping->nr_shared))
        return NULL;
    xa_lock_irq(&mapping->i_pages);
    value = xa_load(&mapping->i_pages, index);
    if (xa_is_value(value)) {
        e = value_entry(value);
        refcount_inc(&e->refs);
    }
    xa_unlock_irq(&mapping->i_pages);
    return e;
}

static struct native_entry *entry_alloc(struct native_source *source,
        pgoff_t index, unsigned long pfn, unsigned int order)
{
    struct native_entry *e = kzalloc(max_t(size_t, sizeof(*e), offsetof(struct native_entry, ready) +
        BITS_TO_LONGS(1U << order) * sizeof(unsigned long)), GFP_KERNEL);
    if (!e) return NULL;
    atomic64_inc(&entry_count);
    atomic64_add(ksize(e), &entry_bytes);
    e->source = source;
    e->index = index;
    e->pfn = pfn;
    e->order = order;
    e->hot = source->hot;
    refcount_set(&e->refs, 1);
    refcount_inc(&source->refs);
    mutex_init(&e->lock);
    return e;
}

/* Split one buddy at a time. Only the path to a modified page expands;
 * untouched runs retain multi-index entries and one source reference. The
 * entry lock serializes faults with publication; xa_lock publishes both
 * children atomically. Readers of the retired parent revalidate the slot. */
static int entry_split(struct address_space *mapping, struct native_entry *e)
{
    XA_STATE(xas, &mapping->i_pages, e->index);
    struct native_entry *left, *right;
    unsigned int order = e->order - 1;
    unsigned long half = 1UL << order;
    int ret = 0;
    left = entry_alloc(e->source, e->index, e->pfn, order);
    right = entry_alloc(e->source, e->index + half, e->pfn + half, order);
    if (!left || !right) { ret = -ENOMEM; goto out; }
    left->hot = right->hot = READ_ONCE(e->hot);
    for (unsigned long n = 0; n < half; n++) {
        if (test_bit(n, e->ready)) __set_bit(n, left->ready);
        if (test_bit(n + half, e->ready)) __set_bit(n, right->ready);
    }
    xas_set_order(&xas, e->index, order);
    xas_split_alloc(&xas, entry_value(e), e->order, GFP_KERNEL);
    if (xas_error(&xas)) { ret = xas_error(&xas); goto out; }
    xas_lock_irq(&xas);
    if (xas_load(&xas) == entry_value(e)) {
        xas_split(&xas, entry_value(e), e->order);
        xas_reset(&xas);
        xas_store(&xas, entry_value(left));
        xas_set_order(&xas, e->index + half, order);
        xas_store(&xas, entry_value(right));
        entry_put(e); /* former XArray ownership */
        left = right = NULL;
    }
    xas_unlock_irq(&xas);
out:
    xas_destroy(&xas);
    if (left) entry_put(left);
    if (right) entry_put(right);
    return ret;
}

static int entry_isolate(struct address_space *mapping, pgoff_t index)
{
    struct native_entry *e;
    int ret;
    while ((e = entry_get(mapping, index))) {
        if (!e->order) { entry_put(e); return 0; }
        mutex_lock(&e->lock);
        ret = entry_split(mapping, e);
        mutex_unlock(&e->lock);
        entry_put(e);
        if (ret) return ret;
    }
    return 0;
}

static int request_wait(__le64 *request)
{
    u64 done;
    int ret = read_poll_timeout(READ_ONCE, done, done, 10, 10000000, false, request[7]);
    if (ret) return ret;
    dma_rmb();
    return -(int)le64_to_cpu(request[5]);
}

static void request_submit(struct idax_device *d, struct native_source *s,
        unsigned int slot, u64 offset, unsigned int pages)
{
    __le64 *r = d->native_requests + slot * IDAX_MAP_WORDS;
    memset(r, 0, IDAX_MAP_BYTES);
    r[0] = cpu_to_le64(s->extent.binding);
    r[1] = cpu_to_le64(s->extent.generation);
    r[2] = cpu_to_le64(offset);
    r[3] = cpu_to_le64((u64)pages << PAGE_SHIFT);
    r[6] = cpu_to_le64(slot);
    dma_wmb();
    writeq(d->native_requests_dma + slot * IDAX_MAP_BYTES, d->control + IDAX_REG_PREPARE);
    atomic64_inc(&d->native_batches);
    if (slot) atomic64_add((u64)pages << PAGE_SHIFT, &d->native_prefetch_bytes);
}

/* Demand and prediction share a fixed two-slot queue. Source identity and
 * generation are checked again by QEMU. Completed predictions are consumed
 * only after revalidating the authoritative file-cache entry. */
static int entry_prepare(struct address_space *mapping, struct native_entry *e,
        pgoff_t index, unsigned int maximum)
{
    struct native_source *s = e->source;
    struct idax_device *d = s->dev;
    unsigned int relative = index - e->index, pages;
    unsigned long end;
    u64 offset = (entry_pfn(e, index) << PAGE_SHIFT) - d->physical;
    __le64 *forecast;
    int ret;
    maximum = min_t(unsigned int, maximum, (1U << e->order) - relative);
    if (s->hot) return maximum;
    if (test_bit(relative, e->ready)) {
        end = find_next_zero_bit(e->ready, relative + maximum, relative);
        return end - relative;
    }
    mutex_lock(&d->native_map_lock);
    if (!d->native_requests) {
        d->native_requests = dmam_alloc_coherent(&d->pci->dev, 2 * IDAX_MAP_BYTES,
            &d->native_requests_dma, GFP_KERNEL);
        if (!d->native_requests) { ret = -ENOMEM; goto out; }
        memset(d->native_requests, 0, 2 * IDAX_MAP_BYTES);
        d->native_requests[7] = d->native_requests[IDAX_MAP_WORDS + 7] = cpu_to_le64(1);
    }
    forecast = d->native_requests + IDAX_MAP_WORDS;
    /* Stream order is shared across source extents. Interleaved seeks into
     * separate source runs must not look like independent sequential scans. */
    if (d->native_stream_mapping == mapping && index == d->native_stream_next)
        d->native_stream_window = d->native_stream_window < 16 ? 16 :
            d->native_stream_window < 64 ? 64 : 512;
    else d->native_stream_window = d->native_stream_mapping ? 1 : 16;
    d->native_stream_mapping = mapping;
    s->window = d->native_stream_window;
    pages = min(maximum, s->window);
    if (le64_to_cpu(forecast[0]) == s->extent.binding &&
        le64_to_cpu(forecast[1]) == s->extent.generation &&
        offset >= le64_to_cpu(forecast[2]) &&
        offset < le64_to_cpu(forecast[2]) + le64_to_cpu(forecast[3])) {
        ret = request_wait(forecast);
        if (ret) goto out;
        pages = min_t(u64, pages, (le64_to_cpu(forecast[2]) +
            le64_to_cpu(forecast[4]) - offset) >> PAGE_SHIFT);
        atomic64_add((u64)pages << PAGE_SHIFT, &d->native_prefetch_hits);
    } else {
        request_submit(d, s, 0, offset, pages);
        ret = request_wait(d->native_requests);
        if (ret) goto out;
    }
    bitmap_set(e->ready, relative, pages);
    atomic64_add(pages, &d->native_prepared);
    s->next = index + pages;
    d->native_stream_next = s->next;
    if (s->window >= 64) {
        struct native_entry *next = entry_get(mapping, s->next);
        if (next && next->source == s) {
            unsigned int predict = min_t(unsigned int, s->window,
                next->index + (1UL << next->order) - s->next);
            if (!request_wait(forecast))
                request_submit(d, s, 1, (entry_pfn(next, s->next) << PAGE_SHIFT) - d->physical, predict);
        }
        if (next) entry_put(next);
    }
    ret = pages;
 out:
    mutex_unlock(&d->native_map_lock);
    return ret;
}

/* Transfer the XArray's reference to a full-page writer. Faults which already
 * acquired a reference revalidate the slot under e->lock before insertion. */
static struct native_entry *entry_take(struct address_space *mapping, pgoff_t index)
{
    struct native_entry *e = NULL;
    void *value;
    int ret = entry_isolate(mapping, index);
    if (ret) return ERR_PTR(ret);
    xa_lock_irq(&mapping->i_pages);
    value = xa_load(&mapping->i_pages, index);
    if (xa_is_value(value)) {
        e = value_entry(value);
        __xa_erase(&mapping->i_pages, index);
        mapping->nr_shared--;
    }
    xa_unlock_irq(&mapping->i_pages);
    return e;
}

/* Called under i_pages lock, after the caller has excluded new shared faults
 * or revoked the affected PTEs. No sleeping owner work runs under that lock. */
void idax_cache_erase(struct address_space *mapping, void *value)
{
    if (!mapping_idax_native(mapping) || !xa_is_value(value))
        return;
    mapping->nr_shared -= 1UL << value_entry(value)->order;
    entry_put(value_entry(value));
}

/* Invalidate a contiguous run once at a 256 KiB boundary. Later overwrites
 * retain the still-shared XArray entries until their own write, and skip PTE
 * work when no alias remains. The native fault-around path restores ordinary
 * folios during revisit; that complete revisit belongs to the COW budget. */
static void unmap_write_run(struct address_space *mapping, pgoff_t index)
{
    unsigned int count = 1;
    if ((index & 63) || !mapping_mapped(mapping)) return;
    xa_lock_irq(&mapping->i_pages);
    while (count < 64 && xa_is_value(xa_load(&mapping->i_pages, index + count)))
        count++;
    xa_unlock_irq(&mapping->i_pages);
    if (count >= 16) unmap_mapping_pages(mapping, index, count, false);
}

int idax_cache_write_begin(const struct kiocb *iocb, struct address_space *mapping,
    loff_t pos, unsigned len, struct folio **foliop, void **fsdata,
    int (*begin)(const struct kiocb *, struct address_space *, loff_t, unsigned, struct folio **, void **))
{
    struct native_entry *e;
    pgoff_t index = pos >> PAGE_SHIFT;
    int ret;
    u64 start = READ_ONCE(mapping->nr_shared) ? stamp() : 0, work;
    /* generic_perform_write retries a short copy with its previous fsdata.
     * ext4's non-delalloc begin does not reset that value. */
    *fsdata = NULL;
    if (!READ_ONCE(mapping->nr_shared) || len != PAGE_SIZE ||
        offset_in_page(pos) || !(e = entry_take(mapping, index)))
        return begin(iocb, mapping, pos, len, foliop, fsdata);
    if (IS_ERR(e)) return PTR_ERR(e);
    mutex_lock(&e->lock);
    unmap_write_run(mapping, index);
    elapsed(PREPARE_NS, start);
    work = stamp();
    /* Native write_begin allocates and locks an ordinary, non-uptodate folio.
     * It can skip old-block reads for a complete overwrite. Keep old PTEs and
     * the source alive until write_end; readers of the new folio wait for its
     * lock. Short copies use ext4's normal non-uptodate retry/error handling. */
    ret = begin(iocb, mapping, pos, len, foliop, fsdata);
    elapsed(BEGIN_NS, work);
    if (ret) {
        if (mapping_mapped(mapping)) unmap_mapping_pages(mapping, index, 1, false);
        mutex_unlock(&e->lock);
        entry_put(e);
    } else if (!profile && (!mapping_mapped(mapping) ||
               !folio_mapped(page_folio(pfn_to_page(e->pfn))))) {
        /* The slot is gone and faults which already got e must recheck it
         * under e->lock. With no old PTE left, write_end needs only ext4's
         * own fsdata. GUP references keep the source alive independently.
         * Profiling retains the context to time the complete copy/end span. */
        mutex_unlock(&e->lock);
        entry_put(e);
    } else {
        if (profile) atomic64_inc(&stats[FULL_CALLS]);
        e->started = start;
        e->write_data = *fsdata;
        *fsdata = entry_value(e);
        e->copy_started = stamp();
    }
    return ret;
}

int idax_cache_write_end(const struct kiocb *iocb, struct address_space *mapping,
    loff_t pos, unsigned len, unsigned copied, struct folio *folio, void *fsdata,
    int (*end)(const struct kiocb *, struct address_space *, loff_t, unsigned, unsigned, struct folio *, void *))
{
    struct native_entry *e;
    int ret;
    u64 work;
    if (!mapping_idax_native(mapping) || (unsigned long)fsdata < PAGE_SIZE || !xa_is_value(fsdata))
        return end(iocb, mapping, pos, len, copied, folio, fsdata);
    e = value_entry(fsdata);
    elapsed(COPY_NS, e->copy_started);
    folio_get(folio);
    work = stamp();
    ret = end(iocb, mapping, pos, len, copied, folio, e->write_data);
    elapsed(END_NS, work);
    work = stamp();
    if (mapping_mapped(mapping) && folio_mapped(page_folio(pfn_to_page(e->pfn)))) {
        if (ret <= 0 || !folio_test_uptodate(folio) ||
            mapping_replace_file_page_from(mapping, pos >> PAGE_SHIFT,
                folio_page(folio, 0), pfn_to_page(e->pfn)))
            unmap_mapping_pages(mapping, pos >> PAGE_SHIFT, 1, false);
    }
    elapsed(ALIAS_NS, work);
    elapsed(TOTAL_NS, e->started);
    folio_put(folio);
    mutex_unlock(&e->lock);
    entry_put(e);
    return ret;
}

int idax_cache_cow(struct address_space *mapping, pgoff_t index, gfp_t gfp)
{
    u64 start = stamp(), work;
    struct native_entry *e;
    struct folio *folio;
    int ret;
    void *old;
    if (!gfpflags_allow_blocking(gfp)) return -EAGAIN;
    ret = entry_isolate(mapping, index);
    if (ret) return ret;
    e = entry_get(mapping, index);
    if (!e)
        return 0;
    if (!gfpflags_allow_blocking(gfp)) { entry_put(e); return -EAGAIN; }
    work = stamp();
    folio = filemap_alloc_folio(gfp, 0, NULL);
    elapsed(ALLOC_NS, work);
    if (!folio) { entry_put(e); return -ENOMEM; }
    mutex_lock(&e->lock);
    if (xa_load(&mapping->i_pages, index) != entry_value(e))
        goto unlock;
    work = stamp();
    memcpy(folio_address(folio), page_address(pfn_to_page(e->pfn)), PAGE_SIZE);
    elapsed(COPY_NS, work);
    folio_mark_uptodate(folio);
    xa_lock_irq(&mapping->i_pages);
    old = __xa_cmpxchg(&mapping->i_pages, index, entry_value(e), NULL, GFP_NOWAIT);
    if (old == entry_value(e))
        idax_cache_erase(mapping, old);
    xa_unlock_irq(&mapping->i_pages);
    if (old != entry_value(e))
        goto unlock;
    ret = filemap_add_folio(mapping, folio, index, gfp);
    if (!ret) {
        work = stamp();
        if (mapping_mapped(mapping) && mapping_replace_file_page_from(mapping,
                index, folio_page(folio, 0), pfn_to_page(e->pfn)))
            unmap_mapping_pages(mapping, index, 1, false);
        elapsed(ALIAS_NS, work);
        folio_unlock(folio);
    } else {
        if (mapping_mapped(mapping))
            unmap_mapping_pages(mapping, index, 1, false);
        if (ret == -EEXIST)
            ret = 0; /* A normal filemap fill won; use its authoritative folio. */
    }
unlock:
    mutex_unlock(&e->lock);
    folio_put(folio);
    entry_put(e);
    if (profile) atomic64_inc(&stats[COW_CALLS]);
    elapsed(COW_NS, start);
    return ret;
}

ssize_t idax_cache_read(struct kiocb *iocb, struct iov_iter *iter)
{
    struct address_space *mapping = iocb->ki_filp->f_mapping;
    pgoff_t index = iocb->ki_pos >> PAGE_SHIFT;
    struct native_entry *e = entry_get(mapping, index);
    loff_t size;
    size_t count, copied;
    ssize_t ret = 0;
    if (!e)
        return 0;
    if (iocb->ki_flags & (IOCB_NOWAIT | IOCB_NOIO)) { entry_put(e); return -EAGAIN; }
    mutex_lock(&e->lock);
    size = i_size_read(mapping->host);
    if (xa_load(&mapping->i_pages, index) != entry_value(e) || iocb->ki_pos >= size)
        goto out;
    count = min_t(u64, min_t(u64, iter->count, size - iocb->ki_pos),
        ((e->index + (1UL << e->order)) << PAGE_SHIFT) - iocb->ki_pos);
    ret = entry_prepare(mapping, e, index, DIV_ROUND_UP(count + offset_in_page(iocb->ki_pos), PAGE_SIZE));
    if (ret < 0) goto out;
    count = min_t(size_t, count, (ret << PAGE_SHIFT) - offset_in_page(iocb->ki_pos));
    WRITE_ONCE(e->hot, true);
    /* A destination fault can reenter this inode through mmap. The held
     * entry reference pins immutable bytes after dropping its mutation lock. */
    mutex_unlock(&e->lock);
    copied = copy_to_iter(page_address(pfn_to_page(entry_pfn(e, index))) + offset_in_page(iocb->ki_pos), count, iter);
    entry_put(e);
    return copied ?: -EFAULT;
out:
    mutex_unlock(&e->lock);
    entry_put(e);
    return ret;
}

vm_fault_t idax_cache_fault(struct vm_fault *vmf)
{
    struct address_space *mapping = vmf->vma->vm_file->f_mapping;
    struct native_entry *e;
    vm_fault_t ret = 0;
    if (!READ_ONCE(mapping->nr_shared))
        return 0;
    filemap_invalidate_lock_shared(mapping);
    /* A VMA prepared before installation can be linked after the native
     * flag is published. Keep such ordinary (possibly VM_LOCKED) mappings
     * on ordinary folios; never insert a device page into their rmap/LRU
     * paths. This also handles mappings already present at installation. */
    if (!(vmf->vma->vm_flags & VM_MIXEDMAP) ||
        ((vmf->flags & FAULT_FLAG_WRITE) && !vmf->cow_page)) {
        int error = idax_cache_cow(mapping, vmf->pgoff, mapping_gfp_mask(mapping));
        ret = error ? VM_FAULT_OOM : 0;
        goto out;
    }
    e = entry_get(mapping, vmf->pgoff);
    if (!e)
        goto out;
    mutex_lock(&e->lock);
    if (vmf->pgoff >= i_size_read(mapping->host) >> PAGE_SHIFT)
        ret = VM_FAULT_SIGBUS;
    else if (xa_load(&mapping->i_pages, vmf->pgoff) == entry_value(e) && vmf->cow_page) {
        copy_highpage(vmf->cow_page, pfn_to_page(entry_pfn(e, vmf->pgoff)));
        __SetPageUptodate(vmf->cow_page);
        ret = finish_fault(vmf);
        if (!ret) ret = VM_FAULT_DONE_COW;
    } else if (xa_load(&mapping->i_pages, vmf->pgoff) == entry_value(e)) {
        struct page **pages;
        unsigned long nr, n;
        int prepared = entry_prepare(mapping, e, vmf->pgoff,
            min_t(unsigned long, (vmf->vma->vm_end - vmf->address) >> PAGE_SHIFT,
                (i_size_read(mapping->host) >> PAGE_SHIFT) - vmf->pgoff));
        if (prepared < 0) { ret = VM_FAULT_SIGBUS; goto fault_unlock; }
        nr = prepared;
        pages = kmalloc_array(nr, sizeof(*pages), GFP_KERNEL);
        if (!pages) { ret = VM_FAULT_OOM; goto fault_unlock; }
        for (n = 0; n < nr; n++) pages[n] = pfn_to_page(entry_pfn(e, vmf->pgoff + n));
        prepared = mapping_native_insert(vmf->vma, vmf->address, pages, &nr);
        kfree(pages);
        ret = prepared == -ENOMEM ? VM_FAULT_OOM : VM_FAULT_NOPAGE;
        WRITE_ONCE(e->hot, true);
    }
fault_unlock:
    mutex_unlock(&e->lock);
    entry_put(e);
out:
    filemap_invalidate_unlock_shared(mapping);
    return ret;
}

vm_fault_t idax_cache_mkwrite(struct vm_fault *vmf)
{
    struct address_space *mapping = vmf->vma->vm_file->f_mapping;
    int ret;
    filemap_invalidate_lock_shared(mapping);
    ret = idax_cache_cow(mapping, vmf->pgoff, mapping_gfp_mask(mapping));
    filemap_invalidate_unlock_shared(mapping);
    return ret ? VM_FAULT_OOM : VM_FAULT_NOPAGE;
}

int idax_cache_materialize(struct address_space *mapping, pgoff_t start, pgoff_t end)
{
    unsigned long index = start;
    void *entry;
    int ret;
    if (!READ_ONCE(mapping->nr_shared))
        return 0;
    filemap_invalidate_lock_shared(mapping);
    while ((entry = xa_find(&mapping->i_pages, &index, end, XA_PRESENT))) {
        if (xa_is_value(entry)) {
            ret = idax_cache_cow(mapping, index, mapping_gfp_mask(mapping));
            if (ret) { filemap_invalidate_unlock_shared(mapping); return ret; }
        }
        if (index++ == ULONG_MAX)
            break;
    }
    filemap_invalidate_unlock_shared(mapping);
    return 0;
}

void idax_cache_invalidate(struct address_space *mapping, pgoff_t start, pgoff_t end)
{
    unsigned long index = start;
    void *value;
    while ((value = xa_find(&mapping->i_pages, &index, end, XA_PRESENT))) {
        struct native_entry *e;
        if (!xa_is_value(value)) goto next;
        e = entry_get(mapping, index);
        if (!e) goto next;
        mutex_lock(&e->lock);
        if (e->index < start || (1UL << e->order) - 1 > end - e->index) {
            int ret = entry_split(mapping, e);
            mutex_unlock(&e->lock);
            entry_put(e);
            if (ret) cond_resched();
            continue;
        }
        if (mapping_mapped(mapping))
            unmap_mapping_pages(mapping, e->index, 1UL << e->order, false);
        xa_lock_irq(&mapping->i_pages);
        value = __xa_cmpxchg(&mapping->i_pages, index, entry_value(e), NULL, GFP_NOWAIT);
        if (value == entry_value(e)) idax_cache_erase(mapping, value);
        xa_unlock_irq(&mapping->i_pages);
        index = e->index + (1UL << e->order) - 1;
        mutex_unlock(&e->lock);
        entry_put(e);
next:
        if (index++ == ULONG_MAX) break;
    }
}

/* Compact each aligned source run after handoff. Existing source generations
 * and ordinary folios are boundaries, including pinned-page exceptions. */
static int entry_compact(struct address_space *mapping, struct native_source *source)
{
    pgoff_t index = source->extent.logical >> PAGE_SHIFT;
    pgoff_t end = index + (source->extent.length >> PAGE_SHIFT);
    while (index < end) {
        struct native_entry *e, *old;
        pgoff_t next, stop = index;
        unsigned int order;
        void *value;
        XA_STATE(xas, &mapping->i_pages, index);
        while (stop < end && stop - index < 512) {
            value = xa_load(&mapping->i_pages, stop);
            if (!xa_is_value(value)) break;
            old = value_entry(value);
            if (old->source != source) break;
            stop += 1UL << old->order;
        }
        if (stop <= index + 1) { index++; continue; }
        order = min_t(unsigned int, ilog2(stop - index), index ? __ffs(index) : 9);
        if (!order) { index++; continue; }
        stop = index + (1UL << order);
        e = entry_alloc(source, index, (source->dev->physical + source->extent.offset +
            ((index << PAGE_SHIFT) - source->extent.logical)) >> PAGE_SHIFT, order);
        if (!e) return -ENOMEM;
        xas_lock_irq(&xas);
        for (next = index; next < stop;) {
            old = value_entry(xa_load(&mapping->i_pages, next));
            next += 1UL << old->order;
            entry_put(old);
        }
        xas_set_order(&xas, index, order);
        xas_store(&xas, entry_value(e));
        xas_unlock_irq(&xas);
        index = stop;
    }
    return 0;
}

static int entry_install_run(struct address_space *mapping, struct native_source *source,
        pgoff_t index, unsigned int pages, u64 *installed)
{
    while (pages) {
        unsigned int order = min_t(unsigned int, min_t(unsigned int, 9, ilog2(pages)),
            index ? __ffs(index) : 9);
        unsigned long pfn = (source->dev->physical + source->extent.offset +
            ((index << PAGE_SHIFT) - source->extent.logical)) >> PAGE_SHIFT;
        struct native_entry *e = entry_alloc(source, index, pfn, order);
        int ret;
        if (!e) return -ENOMEM;
        {
            XA_STATE_ORDER(xas, &mapping->i_pages, index, order);
            do {
                xas_lock_irq(&xas);
                xas_store(&xas, entry_value(e));
                ret = xas_error(&xas);
                if (!ret) mapping->nr_shared += 1UL << order;
                xas_unlock_irq(&xas);
            } while (xas_nomem(&xas, GFP_KERNEL));
        }
        if (ret) { entry_put(e); return ret; }
        *installed += 1UL << order;
        pages -= 1UL << order;
        index += 1UL << order;
    }
    return 0;
}

static int handoff_run(struct address_space *mapping, struct native_source *source,
        pgoff_t index, unsigned int count, u64 *installed)
{
    struct page *old[64] = {}, *pages[64] = {};
    unsigned int n, first;
    int ret = 0;
    u64 work = stamp();
    if (mapping_mapped(mapping)) {
        ret = mapping_native_writeprotect(mapping, index, count);
        if (ret) return ret;
    }
    handoff_elapsed(H_UNMAP_NS, work);
    for (n = 0; n < count; n++) {
        struct folio *folio;
        void *value = xa_load(&mapping->i_pages, index + n);
        if (profile) atomic64_inc(&handoff_stats[H_SCAN]);
        if (!value || xa_is_value(value)) {
            if (value && profile) atomic64_inc(&handoff_stats[H_KEEP_SHARED]);
            continue;
        }
        folio = filemap_get_folio(mapping, index + n);
        if (IS_ERR(folio)) continue;
        folio_lock(folio);
        if (folio->mapping != mapping || folio_order(folio) ||
            folio_test_mlocked(folio) || folio_test_dirty(folio) ||
            folio_test_writeback(folio) || folio_maybe_dma_pinned(folio) ||
            folio_ref_count(folio) > 2 + folio_test_private(folio) + folio_mapcount(folio) ||
            !filemap_release_folio(folio, GFP_KERNEL)) {
            folio_unlock(folio);
            folio_put(folio);
            if (profile) atomic64_inc(&handoff_stats[H_PINNED]);
            continue;
        }
        old[n] = folio_page(folio, 0);
        pages[n] = pfn_to_page((source->dev->physical + source->extent.offset +
            (((index + n) << PAGE_SHIFT) - source->extent.logical)) >> PAGE_SHIFT);
    }
    work = stamp();
    if (mapping_mapped(mapping) &&
        mapping_replace_file_pages_profiled(mapping, index, count, pages, old, NULL))
        unmap_mapping_pages(mapping, index, count, false);
    handoff_elapsed(H_UNMAP_NS, work);
    work = stamp();
    for (n = 0; n < count; n++) {
        if (!old[n]) continue;
        filemap_remove_folio(page_folio(old[n]));
        folio_unlock(page_folio(old[n]));
        put_page(old[n]);
    }
    handoff_elapsed(H_INVALIDATE_NS, work);
    work = stamp();
    for (n = 0; n < count;) {
        if (!pages[n]) { n++; continue; }
        first = n;
        while (n < count && pages[n]) n++;
        ret = entry_install_run(mapping, source, index + first, n - first, installed);
        if (ret) {
            unmap_mapping_pages(mapping, index, count, false);
            break;
        }
    }
    handoff_elapsed(H_INSERT_NS, work);
    return ret;
}

/* Caller supplies file-coordinate extents resolved while the filesystem is
 * quiescent. The descriptor and binding own immutable bytes; writes never
 * consult this control representation again after replacing an entry. */
long idax_native_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_native_install a;
    struct idax_extent *extents;
    struct native_source **sources = NULL;
    struct file *file;
    struct address_space *mapping;
    u64 end = 0;
    unsigned int i;
    int ret;
    u64 started = stamp(), work;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (a.reserved & ~IDAX_NATIVE_HANDOFF || !a.count || a.count > IDAX_MAX_EXTENTS) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    mapping = file->f_mapping;
    ret = -EINVAL;
    if (!S_ISREG(file_inode(file)->i_mode) || IS_DAX(file_inode(file)) ||
        file_inode(file)->i_blkbits != PAGE_SHIFT ||
        strcmp(file_inode(file)->i_sb->s_type->name, "ext4")) goto put_file;
    if (READ_ONCE(file_inode(file)->i_sb->s_writers.frozen) != SB_FREEZE_COMPLETE) {
        ret = -EBUSY;
        goto put_file;
    }
    extents = vmemdup_array_user(u64_to_user_ptr(a.extents), a.count, sizeof(*extents));
    if (IS_ERR(extents)) { ret = PTR_ERR(extents); goto put_file; }
    sources = kcalloc(a.count, sizeof(*sources), GFP_KERNEL);
    if (!sources) { ret = -ENOMEM; goto free_extents; }
    /* Validate and register source descriptors before taking inode locks. */
    work = stamp();
    mutex_lock(&d->lock);
    ret = prepare_retire_queue(d);
    if (ret) goto unlock_device;
    for (i = 0; i < a.count; i++) {
        struct idax_extent *e = &extents[i];
        u64 base, length;
        ret = -EINVAL;
        if (e->logical < end || !e->length || !PAGE_ALIGNED(e->logical | e->offset | e->length) ||
            e->offset & IDAX_OFFSET_REPEAT || e->binding >= IDAX_MAX_BINDINGS ||
            e->logical > i_size_read(file_inode(file)) || e->length > i_size_read(file_inode(file)) - e->logical)
            goto unlock_device;
        if (!idax_binding_read(d, e->binding, IDAX_READY) ||
            idax_binding_read(d, e->binding, IDAX_FLAGS) & (IDAX_BINDING_POOL | IDAX_BINDING_WRITABLE) ||
            idax_binding_read(d, e->binding, IDAX_GENERATION) != e->generation) { ret = -ESTALE; goto unlock_device; }
        base = idax_binding_read(d, e->binding, IDAX_OFFSET);
        length = idax_binding_read(d, e->binding, IDAX_LENGTH);
        if (e->offset < base || e->offset - base >= length || e->length > length - (e->offset - base))
            goto unlock_device;
        sources[i] = kzalloc(sizeof(**sources), GFP_KERNEL);
        if (!sources[i]) { ret = -ENOMEM; goto unlock_device; }
        sources[i]->dev = d;
        sources[i]->extent = *e;
        sources[i]->hot = a.reserved & IDAX_NATIVE_HANDOFF;
        refcount_set(&sources[i]->refs, 1);
        INIT_DELAYED_WORK(&sources[i]->release, native_source_release);
        ret = idax_binding_ref(d, e, true);
        if (!ret) {
            ret = idax_get_pages(d, e->offset, e->length);
            if (ret) idax_binding_ref(d, e, false);
        }
        if (ret) { kfree(sources[i]); sources[i] = NULL; goto unlock_device; }
        atomic64_add(ksize(sources[i]), &source_bytes);
        end = e->logical + e->length;
    }
    mutex_unlock(&d->lock);
    handoff_elapsed(H_REGISTER_NS, work);
    if (a.reserved & IDAX_NATIVE_HANDOFF)
        lru_add_drain_all();
    mapping_native_vmas(mapping);
    inode_lock(file_inode(file));
    ret = filemap_write_and_wait(mapping);
    if (ret) goto unlock_inode;
    filemap_invalidate_lock(mapping);
    if (!(a.reserved & IDAX_NATIVE_HANDOFF)) {
        ret = invalidate_inode_pages2(mapping);
        if (ret) goto unlock_mapping;
        if (!mapping_empty(mapping)) { ret = -EBUSY; goto unlock_mapping; }
    }
    if (!mapping_idax_native(mapping)) {
        XA_STATE(xas, &mapping->i_pages, 0);
        void *value;
        /* Ordinary mappings may contain workingset shadow values. They must
         * leave before the native value interpretation becomes visible. */
        xas_set_update(&xas, workingset_update_node);
        spin_lock(&mapping->host->i_lock);
        xas_lock_irq(&xas);
        xas_for_each(&xas, value, ULONG_MAX)
            if (xa_is_value(value)) xas_store(&xas, NULL);
        set_bit(AS_IDAX_NATIVE, &mapping->flags);
        xas_unlock_irq(&xas);
        spin_unlock(&mapping->host->i_lock);
    }
    mapping_set_folio_order_range(mapping, 0, 0);
    a.installed = 0;
    for (i = 0; i < a.count; i++) {
        struct idax_extent *extent = &extents[i];
        struct native_source *source = sources[i];
        u64 pos;
        if (a.reserved & IDAX_NATIVE_HANDOFF) {
            for (pos = 0; pos < extent->length; pos += 64 * PAGE_SIZE) {
                ret = handoff_run(mapping, source, (extent->logical + pos) >> PAGE_SHIFT,
                    min_t(u64, 64, (extent->length - pos) >> PAGE_SHIFT), &a.installed);
                if (ret) break;
            }
            if (!ret) ret = entry_compact(mapping, source);
        } else {
            ret = entry_install_run(mapping, source, extent->logical >> PAGE_SHIFT,
                extent->length >> PAGE_SHIFT, &a.installed);
        }
        if (ret) break;
    }
    /* Partially installed immutable entries remain valid on allocation error.
     * Repeating the operation first invalidates them, with balanced references. */
unlock_mapping:
    filemap_invalidate_unlock(mapping);
unlock_inode:
    inode_unlock(file_inode(file));
    if (!ret && copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
    goto free_extents;
unlock_device:
    mutex_unlock(&d->lock);
free_extents:
    if (sources) {
        for (i = 0; i < a.count; i++)
            if (sources[i]) source_put(sources[i]);
        kfree(sources);
    }
    kvfree(extents);
put_file:
    fput(file);
    handoff_elapsed(H_TOTAL_NS, started);
    return ret;
}
