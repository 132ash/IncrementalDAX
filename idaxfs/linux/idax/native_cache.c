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
#include <linux/sched/mm.h>
#include "view.h"
#include "protocol.h"
#include "page_map.h"
#define CREATE_TRACE_POINTS
#include "native_trace.h"

/* Built-in file-cache integration uses the same XArray shadow-node accounting
 * as mm/truncate.c while switching an ordinary mapping to native entries. */
extern void workingset_update_node(struct xa_node *node);

static bool demand_batch = true;
module_param(demand_batch, bool, 0644);
static bool profile;
module_param(profile, bool, 0644);
static bool cache_source_policy = true;
module_param(cache_source_policy, bool, 0644);
static unsigned long source_policy_epoch;
module_param(source_policy_epoch, ulong, 0644);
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

struct native_binding {
    struct idax_device *dev;
    struct idax_extent extent;
    u64 base, length;
    unsigned long *policy_windows, policy_epoch;
    unsigned int policy_bits;
    struct xarray *registry;
    refcount_t refs;
};

static void native_binding_put(struct native_binding *b)
{
    if (refcount_dec_and_test(&b->refs)) {
        lockdep_assert_held(&b->dev->lock);
        if (b->registry) xa_erase(b->registry, b->extent.binding);
        WARN_ON(idax_binding_ref(b->dev, &b->extent, false));
        if (b->policy_windows) {
            atomic64_sub(BITS_TO_LONGS(b->policy_bits) * sizeof(unsigned long), &source_bytes);
            bitmap_free(b->policy_windows);
        }
        kfree(b);
    }
}

struct native_source {
    struct native_binding *binding;
    struct idax_device *dev;
    struct idax_extent extent;
    refcount_t refs;
    struct delayed_work release;
    u64 predict_end;
    bool hot, pages_held;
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

/* The second bitmap records observed access independently of explicit EPT
 * preparation. Direct faults never claim the ready bitmap. */
static unsigned long *entry_accessed(struct native_entry *e)
{
    return e->ready + BITS_TO_LONGS(1U << e->order);
}

static unsigned long *entry_faults(struct native_entry *e)
{
    return e->ready + 2 * BITS_TO_LONGS(1U << e->order);
}
static unsigned long *entry_reads(struct native_entry *e)
{
    return e->ready + 3 * BITS_TO_LONGS(1U << e->order);
}
static unsigned long *entry_ptes(struct native_entry *e)
{
    return e->ready + 4 * BITS_TO_LONGS(1U << e->order);
}

static unsigned long entry_pfn(struct native_entry *e, pgoff_t index)
{
    return e->pfn + index - e->index;
}

static void observe_access(struct native_entry *e, unsigned int kind,
                           pgoff_t index, unsigned long pages)
{
    if (pages && trace_idax_native_access_enabled())
        trace_idax_native_access(kind, e->source->extent.binding, e->source->extent.generation,
            ((u64)entry_pfn(e, index) << PAGE_SHIFT) - e->source->dev->physical,
            (u64)pages << PAGE_SHIFT);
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
    if (s->pages_held && idax_pages_busy(s->dev, s->extent.offset, s->extent.length)) {
        queue_delayed_work(s->dev->native_retire_queue, &s->release, msecs_to_jiffies(20));
        return;
    }
    mutex_lock(&s->dev->lock);
    if (s->binding) native_binding_put(s->binding);
    else WARN_ON(idax_binding_ref(s->dev, &s->extent, false));
    mutex_unlock(&s->dev->lock);
    if (s->pages_held) idax_put_pages(s->dev, s->extent.offset, s->extent.length);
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
    if (!a.count || a.count > 8192 || !a.flags || (a.flags & ~31ULL)) return -EINVAL;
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
                if (a.flags & 28) {
                    unsigned long *bits = a.flags & 16 ? entry_ptes(e) :
                        a.flags & 8 ? entry_reads(e) : entry_faults(e);
                    begin = find_next_bit(bits, end, begin);
                    if (begin < end) end = find_next_zero_bit(bits, end, begin);
                } else if ((a.flags & 2) && READ_ONCE(e->hot) && !e->source->hot) {
                    begin = find_next_bit(entry_accessed(e), end, begin);
                    if (begin < end) end = find_next_zero_bit(entry_accessed(e), end, begin);
                }
                row.logical = (e->index + begin) << PAGE_SHIFT;
                row.length = (end - begin) << PAGE_SHIFT;
                row.offset = ((e->pfn + begin) << PAGE_SHIFT) - d->physical;
                row.binding = e->source->extent.binding;
                row.generation = e->source->extent.generation;
                index = e->index + end - 1;
                emit = row.length && ((a.flags & 28) || ((a.flags & 2) && READ_ONCE(e->hot)));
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
        5 * BITS_TO_LONGS(1U << order) * sizeof(unsigned long)), GFP_KERNEL);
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
        if (test_bit(n, entry_accessed(e))) __set_bit(n, entry_accessed(left));
        if (test_bit(n + half, entry_accessed(e))) __set_bit(n, entry_accessed(right));
        if (test_bit(n, entry_faults(e))) __set_bit(n, entry_faults(left));
        if (test_bit(n + half, entry_faults(e))) __set_bit(n, entry_faults(right));
        if (test_bit(n, entry_reads(e))) __set_bit(n, entry_reads(left));
        if (test_bit(n + half, entry_reads(e))) __set_bit(n, entry_reads(right));
        if (test_bit(n, entry_ptes(e))) __set_bit(n, entry_ptes(left));
        if (test_bit(n + half, entry_ptes(e))) __set_bit(n, entry_ptes(right));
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

long idax_native_read_stats_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_native_read_stats a = { .values = {
        atomic64_read(&d->native_direct_pages), atomic64_read(&d->native_demand_requests),
        atomic64_read(&d->native_waits), atomic64_read(&d->native_wait_ns),
        atomic64_read(&d->native_merged), atomic64_read(&d->native_inflight),
        atomic64_read(&d->native_peak), d->native_irq ? (d->native_msi ? 2 : 1) : 0 } };
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}

static bool request_done(__le64 *r)
{
    return le64_to_cpu(READ_ONCE(r[7])) == le64_to_cpu(READ_ONCE(r[6]));
}

/* A submitted request owns its source until completion, even if prediction
 * is never consumed. Reap on IRQ as well as submission, so closing the last
 * file cannot retain a source in an idle forecast slot. */
static void request_reap(struct idax_device *d)
{
    unsigned int slot;
    lockdep_assert_held(&d->native_map_lock);
    if (!d->native_requests) return;
    for (slot = 0; slot < 2; slot++) {
        __le64 *r = d->native_requests + slot * IDAX_MAP_WORDS;
        if (d->native_request_sources[slot] && request_done(r)) {
            dma_rmb();
            atomic64_sub(le64_to_cpu(r[3]), &d->native_inflight);
            source_put(d->native_request_sources[slot]);
            d->native_request_sources[slot] = NULL;
        }
    }
}

static void native_complete_work(struct work_struct *work)
{
    struct idax_device *d = container_of(work, struct idax_device, native_complete_work);
    mutex_lock(&d->native_map_lock);
    request_reap(d);
    mutex_unlock(&d->native_map_lock);
    wake_up_all(&d->native_map_wait);
}

void idax_native_requests_init(struct idax_device *d)
{
    init_waitqueue_head(&d->native_map_wait);
    INIT_WORK(&d->native_complete_work, native_complete_work);
}

static int request_wait(struct idax_device *d, __le64 *r)
{
    u64 started;
    long result;
    if (request_done(r)) goto complete;
    started = ktime_get_ns();
    atomic64_inc(&d->native_waits);
    if (d->native_irq)
        result = wait_event_timeout(d->native_map_wait, request_done(r), 10 * HZ) ? 0 : -ETIMEDOUT;
    else {
        u64 done;
        result = read_poll_timeout(READ_ONCE, done,
            le64_to_cpu(done) == le64_to_cpu(r[6]), 10, 10000000, false, r[7]);
    }
    atomic64_add(ktime_get_ns() - started, &d->native_wait_ns);
    if (result) return result;
complete:
    dma_rmb();
    return -(int)le64_to_cpu(r[5]);
}

static void request_submit(struct idax_device *d, struct native_source *s,
        unsigned int slot, u64 offset, unsigned int pages, bool hint)
{
    __le64 *r = d->native_requests + slot * IDAX_MAP_WORDS;
    u64 inflight;
    lockdep_assert_held(&d->native_map_lock);
    WARN_ON(d->native_request_users[slot] || d->native_request_sources[slot]);
    refcount_inc(&s->refs);
    d->native_request_sources[slot] = s;
    memset(r, 0, IDAX_MAP_BYTES);
    r[0] = cpu_to_le64(s->extent.binding);
    r[1] = cpu_to_le64(s->extent.generation);
    r[2] = cpu_to_le64(offset);
    r[3] = cpu_to_le64((u64)pages << PAGE_SHIFT);
    r[5] = cpu_to_le64(hint ? IDAX_MAP_HINT : 0);
    r[6] = cpu_to_le64((++d->native_request_sequence << 1) | slot);
    inflight = atomic64_add_return((u64)pages << PAGE_SHIFT, &d->native_inflight);
    if (inflight > atomic64_read(&d->native_peak)) atomic64_set(&d->native_peak, inflight);
    dma_wmb();
    writeq(d->native_requests_dma + slot * IDAX_MAP_BYTES, d->control + IDAX_REG_PREPARE);
    atomic64_inc(&d->native_batches);
    if (slot && !hint) atomic64_add((u64)pages << PAGE_SHIFT, &d->native_prefetch_bytes);
    if (!slot) atomic64_inc(&d->native_demand_requests);
}

/* Each open file and each VMA owns one bounded stream word. cmpxchg permits
 * concurrent faults under mmap's shared lock without allocating a stream or
 * keeping a pointer beyond close/unmap. The next index and window publish as
 * one value. An unknown stream starts with exactly the demand page. */
static unsigned int stream_pages(u64 *state, pgoff_t index, unsigned int maximum, unsigned int *chosen)
{
    u64 old, next;
    unsigned int window, pages;
    do {
        old = READ_ONCE(*state);
        window = old & 1023;
        if (old && (old >> 10) == index + 1)
            window = window < 16 ? 16 : window < 64 ? 64 : 512;
        else window = 1;
        pages = min(maximum, window);
        next = ((u64)(index + pages + 1) << 10) | window;
    } while (cmpxchg(state, old, next) != old);
    *chosen = window;
    return pages;
}

static void stream_clip(u64 *state, pgoff_t index, unsigned int requested, unsigned int used)
{
    u64 old = READ_ONCE(*state);
    if (used != requested && (old >> 10) == index + requested + 1)
        cmpxchg(state, old, ((u64)(index + used + 1) << 10) | (old & 1023));
}

/* Cache policy acknowledgements under native_map_lock. This records neither
 * residency nor installed EPTs. Incoming migration advances the guest epoch
 * after the host reinitializes its VMA policy. */
static bool source_policy_known(struct native_binding *b, u64 offset, u64 length)
{
    unsigned int first, last;
    if (!cache_source_policy || !b || !b->policy_windows) return false;
    if (!length || offset < b->base || offset - b->base >= b->length ||
        length > b->length - (offset - b->base)) return false;
    if (b->policy_epoch != READ_ONCE(source_policy_epoch)) {
        bitmap_zero(b->policy_windows, b->policy_bits);
        b->policy_epoch = READ_ONCE(source_policy_epoch);
    }
    first = (offset >> 21) - (b->base >> 21);
    last = ((offset + length - 1) >> 21) - (b->base >> 21) + 1;
    return last <= b->policy_bits && find_next_zero_bit(b->policy_windows, last, first) == last;
}

static void source_policy_remember(struct native_binding *b, u64 offset, u64 length)
{
    u64 first, end;
    if (!cache_source_policy || !b) return;
    if (!length || offset < b->base || offset - b->base >= b->length ||
        length > b->length - (offset - b->base)) return;
    first = max_t(u64, offset >> 21, DIV_ROUND_UP_ULL(b->base, 2 << 20));
    end = min_t(u64, DIV_ROUND_UP_ULL(offset + length, 2 << 20), (b->base + b->length) >> 21);
    if (first >= end) return;
    if (!b->policy_windows) {
        b->policy_bits = DIV_ROUND_UP_ULL((b->base & ((2 << 20) - 1)) + b->length, 2 << 20);
        b->policy_windows = bitmap_zalloc(b->policy_bits, GFP_NOFS);
        if (!b->policy_windows) return;
        atomic64_add(BITS_TO_LONGS(b->policy_bits) * sizeof(unsigned long), &source_bytes);
        b->policy_epoch = READ_ONCE(source_policy_epoch);
    }
    bitmap_set(b->policy_windows, first - (b->base >> 21), end - first);
}

/* Submit known read coverage or a confirmed sequential window. The host
 * density policy selects large-page faults or bounded small-page preparation. */
static void entry_predict(struct native_source *s, u64 offset, unsigned int pages)
{
    struct idax_device *d = s->dev;
    __le64 *r;
    if (pages < 2) return;
    mutex_lock(&d->native_map_lock);
    if (source_policy_known(s->binding, offset, (u64)pages << PAGE_SHIFT)) goto out;
    if (!d->native_requests) {
        d->native_requests = dmam_alloc_coherent(&d->pci->dev, 2 * IDAX_MAP_BYTES,
            &d->native_requests_dma, GFP_KERNEL);
        if (!d->native_requests) goto out;
        memset(d->native_requests, 0, 2 * IDAX_MAP_BYTES);
    }
    request_reap(d);
    r = d->native_requests + IDAX_MAP_WORDS;
    if (le64_to_cpu(r[0]) == s->extent.binding && le64_to_cpu(r[1]) == s->extent.generation &&
        offset >= le64_to_cpu(r[2]) && offset + ((u64)pages << PAGE_SHIFT) <= le64_to_cpu(r[2]) + le64_to_cpu(r[3])) goto out;
    if (!d->native_request_users[1] && !d->native_request_sources[1]) {
        request_submit(d, s, 1, offset, pages, true);
        /* Density policy may prepare a small known read on another vCPU.
         * Retain the slot while waiting; legacy policy hints complete inline. */
        if (!request_done(r)) {
            d->native_request_users[1]++;
            mutex_unlock(&d->native_map_lock);
            request_wait(d, r);
            mutex_lock(&d->native_map_lock);
            d->native_request_users[1]--;
            request_reap(d);
            wake_up_all(&d->native_map_wait);
        }
        if (request_done(r)) {
            dma_rmb();
            if (!le64_to_cpu(r[5]) && (le64_to_cpu(r[4]) & IDAX_MAP_POLICY_HUGE))
                source_policy_remember(s->binding, offset, (u64)pages << PAGE_SHIFT);
        }
    }
out:
    mutex_unlock(&d->native_map_lock);
}

/* Device descriptors and source references already make bound immutable
 * bytes accessible. A lone demand accesses them through normal KVM faults;
 * confirmed streams only change host policy before their demand faults. */
static int entry_prepare(struct address_space *mapping, struct native_entry *e,
        pgoff_t index, unsigned int maximum, u64 *stream, bool reading)
{
    struct native_source *s = e->source;
    struct idax_device *d = s->dev;
    unsigned int relative = index - e->index, pages, requested, window;
    pgoff_t limit = index + maximum;
    unsigned long end;
    u64 offset = (entry_pfn(e, index) << PAGE_SHIFT) - d->physical;
    __le64 *forecast;
    int ret;
    requested = maximum;
    maximum = min_t(unsigned int, maximum, (1U << e->order) - relative);
    if (s->hot) return maximum;
    if (demand_batch) {
        unsigned int chosen;
        pages = min(maximum, reading ? 512U : 16U);
        if (!reading) {
            /* Guest fault-around does not fetch host body pages. Keep it at
             * 16 pages on a jump as well, like ordinary filemap fault-around. */
            u64 old, next;
            do {
                old = READ_ONCE(*stream);
                chosen = old && (old >> 10) == index + 1 ? min_t(unsigned int, 512, max_t(unsigned int, 16, (old & 1023) * 4)) : 1;
                next = ((u64)(index + pages + 1) << 10) | chosen;
            } while (cmpxchg(stream, old, next) != old);
        }
        if ((reading && requested >= 2 && !e->hot) ||
            (!reading && (chosen >= 64 || !test_bit(relative, entry_accessed(e))))) {
            unsigned int predicted = min_t(u64, 2048,
                ((s->predict_end ?: s->extent.logical + s->extent.length) - ((u64)index << PAGE_SHIFT)) >> PAGE_SHIFT);
            if (reading) predicted = min(predicted, requested);
            /* A new mmap window gets one bounded 64 KiB I/O/EPT batch.
             * Repeated mappings reuse the installed window; only confirmed
             * sequential streams grow beyond the normal fault-around span. */
            else if (chosen < 64) predicted = min(predicted, pages);
            entry_predict(s, offset, predicted);
        }
        bitmap_set(entry_accessed(e), relative, pages);
        atomic64_add(pages, &d->native_direct_pages);
        return pages;
    }
    requested = pages = stream_pages(stream, index, maximum, &window);
    if (test_bit(relative, e->ready)) {
        end = find_next_zero_bit(e->ready, relative + pages, relative);
        pages = end - relative;
        stream_clip(stream, index, requested, pages);
        bitmap_set(entry_accessed(e), relative, pages);
        return pages;
    }
    if (pages == 1) {
        bitmap_set(entry_accessed(e), relative, 1);
        atomic64_inc(&d->native_direct_pages);
        return 1;
    }
retry:
    mutex_lock(&d->native_map_lock);
    if (!d->native_requests) {
        d->native_requests = dmam_alloc_coherent(&d->pci->dev, 2 * IDAX_MAP_BYTES,
            &d->native_requests_dma, GFP_KERNEL);
        if (!d->native_requests) { ret = -ENOMEM; goto out; }
        memset(d->native_requests, 0, 2 * IDAX_MAP_BYTES);
    }
    request_reap(d);
    /* Share an already arrived overlapping request. A waiter pins its slot
     * while sleeping, preventing reuse until its completion is consumed. */
    for (unsigned int slot = 0; slot < 2; slot++) {
        __le64 *r = d->native_requests + slot * IDAX_MAP_WORDS;
        if (le64_to_cpu(r[3]) && le64_to_cpu(r[0]) == s->extent.binding &&
            le64_to_cpu(r[1]) == s->extent.generation && offset >= le64_to_cpu(r[2]) &&
            offset < le64_to_cpu(r[2]) + le64_to_cpu(r[3])) {
            pages = min_t(u64, pages, (le64_to_cpu(r[2]) + le64_to_cpu(r[3]) - offset) >> PAGE_SHIFT);
            forecast = r;
            atomic64_inc(&d->native_merged);
            if (slot) atomic64_add((u64)pages << PAGE_SHIFT, &d->native_prefetch_hits);
            goto wait;
        }
    }
    forecast = d->native_requests;
    if (d->native_request_users[0] || d->native_request_sources[0]) {
        mutex_unlock(&d->native_map_lock);
        if (!wait_event_timeout(d->native_map_wait,
            !READ_ONCE(d->native_request_users[0]) && request_done(d->native_requests), 10 * HZ))
            return -ETIMEDOUT;
        goto retry;
    }
    request_submit(d, s, 0, offset, pages, false);
wait:
    {
        unsigned int slot = (forecast - d->native_requests) / IDAX_MAP_WORDS;
        d->native_request_users[slot]++;
        mutex_unlock(&d->native_map_lock);
        ret = request_wait(d, forecast);
        mutex_lock(&d->native_map_lock);
        d->native_request_users[slot]--;
        request_reap(d);
        wake_up_all(&d->native_map_wait);
        if (ret) goto out;
        if ((le64_to_cpu(forecast[4]) & ~IDAX_MAP_POLICY_HUGE) < offset - le64_to_cpu(forecast[2]) + ((u64)pages << PAGE_SHIFT)) {
            ret = -EIO;
            goto out;
        }
    }
    stream_clip(stream, index, requested, pages);
    bitmap_set(e->ready, relative, pages);
    bitmap_set(entry_accessed(e), relative, pages);
    atomic64_add(pages, &d->native_prepared);
    forecast = d->native_requests + IDAX_MAP_WORDS;
    if (window >= 64 && index + pages < limit &&
        !d->native_request_users[1] && !d->native_request_sources[1]) {
        pgoff_t next_index = index + pages;
        struct native_entry *next = entry_get(mapping, next_index);
        if (next && next->source == s) {
            unsigned int predict = min_t(unsigned int, min_t(pgoff_t, window, limit - next_index),
                next->index + (1UL << next->order) - next_index);
            request_submit(d, s, 1, (entry_pfn(next, next_index) << PAGE_SHIFT) - d->physical, predict, false);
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
    idax_catalog_invalidate(mapping);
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
    ret = idax_catalog_dirty(mapping->host, pos, pos + len);
    if (ret) return ret;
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
    ret = entry_prepare(mapping, e, index, DIV_ROUND_UP(min_t(u64, iter->count, size - iocb->ki_pos) + offset_in_page(iocb->ki_pos), PAGE_SIZE),
        &iocb->ki_filp->f_ra.idax_stream, true);
    if (ret < 0) goto out;
    count = min_t(size_t, count, (ret << PAGE_SHIFT) - offset_in_page(iocb->ki_pos));
    WRITE_ONCE(e->hot, true);
    /* A destination fault can reenter this inode through mmap. The held
     * entry reference pins immutable bytes after dropping its mutation lock. */
    mutex_unlock(&e->lock);
    copied = copy_to_iter(page_address(pfn_to_page(entry_pfn(e, index))) + offset_in_page(iocb->ki_pos), count, iter);
    if (copied) {
        mutex_lock(&e->lock);
        bitmap_set(entry_reads(e), index - e->index, DIV_ROUND_UP(copied + offset_in_page(iocb->ki_pos), PAGE_SIZE));
        observe_access(e, 1, index, DIV_ROUND_UP(copied + offset_in_page(iocb->ki_pos), PAGE_SIZE));
        mutex_unlock(&e->lock);
    }
    entry_put(e);
    return copied ?: -EFAULT;
out:
    mutex_unlock(&e->lock);
    entry_put(e);
    return ret;
}

/* A short read can leave an order-0 prefix next to a larger lazy extent.
 * Lock adjacent entries in logical order and fill one normal 16-page fault
 * window, retaining each source until insertion completes. */
static vm_fault_t native_fault_window(struct vm_fault *vmf, struct address_space *mapping)
{
    struct native_entry *entries[16];
    struct page *pages[16];
    pgoff_t first = max_t(pgoff_t, vmf->pgoff & ~15UL, vmf->vma->vm_pgoff);
    pgoff_t last = min_t(pgoff_t, (vmf->pgoff & ~15UL) + 16,
        min_t(pgoff_t, i_size_read(mapping->host) >> PAGE_SHIFT,
            vmf->vma->vm_pgoff + ((vmf->vma->vm_end - vmf->vma->vm_start) >> PAGE_SHIFT)));
    pgoff_t pos = first;
    unsigned int count = 0, locked = 0, n;
    unsigned long nr = last - first;
    vm_fault_t result = 0;
    int ret;
    if (first >= last || vmf->pgoff >= last) return 0;
    while (pos < last) {
        struct native_entry *e = entry_get(mapping, pos);
        if (!e) goto out;
        entries[count++] = e;
        pos = e->index + (1UL << e->order);
    }
    for (n = 0; n < count; n++) {
        /* Never wait on a second entry while retaining another entry lock.
         * A contended window falls back to the ordinary single-entry fault. */
        if (n) { if (!mutex_trylock(&entries[n]->lock)) goto out; }
        else mutex_lock(&entries[n]->lock);
        locked++;
    }
    pos = first;
    for (n = 0; n < count; n++) {
        struct native_entry *e = entries[n];
        pgoff_t end = min_t(pgoff_t, last, e->index + (1UL << e->order));
        if (xa_load(&mapping->i_pages, pos) != entry_value(e) || last > i_size_read(mapping->host) >> PAGE_SHIFT) goto out;
        bitmap_set(entry_accessed(e), pos - e->index, end - pos);
        if (vmf->pgoff >= pos && vmf->pgoff < end) {
            __set_bit(vmf->pgoff - e->index, entry_faults(e));
            observe_access(e, 2, vmf->pgoff, 1);
        }
        WRITE_ONCE(e->hot, true);
        for (; pos < end; pos++) pages[pos - first] = pfn_to_page(entry_pfn(e, pos));
    }
    atomic64_add(nr, &entries[0]->source->dev->native_direct_pages);
    ret = mapping_native_insert(vmf->vma,
        vmf->address - ((vmf->pgoff - first) << PAGE_SHIFT), pages, &nr);
    /* insert_pages returns the remaining suffix, including a partial failure.
     * Record successful PTE publication separately from read preparation. */
    last -= nr;
    for (n = 0; n < count; n++) {
        struct native_entry *e = entries[n];
        pgoff_t begin = max(first, e->index);
        pgoff_t end = min_t(pgoff_t, last, e->index + (1UL << e->order));
        if (begin < end) {
            bitmap_set(entry_ptes(e), begin - e->index, end - begin);
            observe_access(e, 3, begin, end - begin);
        }
    }
    result = ret == -ENOMEM ? VM_FAULT_OOM : VM_FAULT_NOPAGE;
out:
    while (locked) mutex_unlock(&entries[--locked]->lock);
    while (count) entry_put(entries[--count]);
    return result;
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
    if (!e) goto out;
    if (demand_batch && !vmf->cow_page && e->order < 4 && !e->source->hot) {
        entry_put(e);
        ret = native_fault_window(vmf, mapping);
        if (ret) goto out;
        e = entry_get(mapping, vmf->pgoff);
        if (!e) goto out;
    }
    mutex_lock(&e->lock);
    if (vmf->pgoff >= i_size_read(mapping->host) >> PAGE_SHIFT)
        ret = VM_FAULT_SIGBUS;
    else if (xa_load(&mapping->i_pages, vmf->pgoff) == entry_value(e) && vmf->cow_page) {
        __set_bit(vmf->pgoff - e->index, entry_faults(e));
        observe_access(e, 2, vmf->pgoff, 1);
        __set_bit(vmf->pgoff - e->index, entry_accessed(e));
        WRITE_ONCE(e->hot, true);
        copy_highpage(vmf->cow_page, pfn_to_page(entry_pfn(e, vmf->pgoff)));
        __SetPageUptodate(vmf->cow_page);
        ret = finish_fault(vmf);
        if (!ret) ret = VM_FAULT_DONE_COW;
    } else if (xa_load(&mapping->i_pages, vmf->pgoff) == entry_value(e)) {
        struct page **pages;
        unsigned long nr, n, requested;
        pgoff_t index = demand_batch ? max_t(pgoff_t, max_t(pgoff_t,
            vmf->pgoff & ~15UL, e->index), vmf->vma->vm_pgoff) : vmf->pgoff;
        unsigned long address = vmf->address - ((vmf->pgoff - index) << PAGE_SHIFT);
        int prepared = entry_prepare(mapping, e, index,
            min_t(unsigned long, (vmf->vma->vm_end - address) >> PAGE_SHIFT,
                (i_size_read(mapping->host) >> PAGE_SHIFT) - index),
            &vmf->vma->vm_idax_stream, false);
        __set_bit(vmf->pgoff - e->index, entry_faults(e));
        observe_access(e, 2, vmf->pgoff, 1);
        if (prepared < 0) { ret = VM_FAULT_SIGBUS; goto fault_unlock; }
        requested = nr = prepared;
        pages = kmalloc_array(nr, sizeof(*pages), GFP_KERNEL);
        if (!pages) { ret = VM_FAULT_OOM; goto fault_unlock; }
        for (n = 0; n < nr; n++) pages[n] = pfn_to_page(entry_pfn(e, index + n));
        prepared = mapping_native_insert(vmf->vma, address, pages, &nr);
        bitmap_set(entry_ptes(e), index - e->index, requested - nr);
        observe_access(e, 3, index, requested - nr);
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
    int ret = idax_catalog_dirty(mapping->host, (loff_t)vmf->pgoff << PAGE_SHIFT, ((loff_t)vmf->pgoff + 1) << PAGE_SHIFT);
    if (ret) return VM_FAULT_OOM;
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
        sources[i]->pages_held = true;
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

#include "native_catalog.inc"
