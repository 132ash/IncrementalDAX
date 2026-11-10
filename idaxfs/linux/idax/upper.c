// SPDX-License-Identifier: GPL-2.0-only
/* Full-page COW storage, prepared resources and private DAX index publication. */
#include <linux/bio.h>
#include <linux/dax.h>
#include <linux/completion.h>
#include <linux/file.h>
#include <linux/pagemap.h>
#include <linux/uio.h>
#include <linux/sort.h>
#include <linux/moduleparam.h>
#include <linux/init.h>
#include <linux/ktime.h>
#include <linux/slab.h>
#include "upper.h"
#include "handoff.h"

/* Each cache reader touches one shard. Structural changes drain all shards;
 * complete fresh pages use release/acquire publication under u->lock.
 * The serial lock gives writers a single acquisition order. Separate lockdep
 * classes describe that order without treating the shards as recursive locks. */
static struct lock_class_key cache_gate_keys[IDAX_CACHE_GATES];

void idax_upper_lock(struct idax_upper *u)
{
    unsigned int i;
    down_write(&u->lock);
    for (i = 0; i < IDAX_CACHE_GATES; i++)
        down_write(&u->cache_gates[i].lock);
}

void idax_upper_unlock(struct idax_upper *u)
{
    unsigned int i = IDAX_CACHE_GATES;
    while (i)
        up_write(&u->cache_gates[--i].lock);
    up_write(&u->lock);
}

/* Cache hits hold a range only around bounded, no-fault copies. */
static bool range_spin = true;
module_param(range_spin, bool, 0444);
MODULE_PARM_DESC(range_spin, "Use rw spinlocks for bounded cached copies");
struct idax_range_lock {
    union {
        rwlock_t spin;
        struct rw_semaphore sem;
    };
};
static void range_read_lock(struct idax_range_lock *lock)
{
    if (range_spin) read_lock(&lock->spin); else down_read(&lock->sem);
}
static void range_read_unlock(struct idax_range_lock *lock)
{
    if (range_spin) read_unlock(&lock->spin); else up_read(&lock->sem);
}
static void range_write_lock(struct idax_range_lock *lock)
{
    if (range_spin) write_lock(&lock->spin); else down_write(&lock->sem);
}
static void range_write_unlock(struct idax_range_lock *lock)
{
    if (range_spin) write_unlock(&lock->spin); else up_write(&lock->sem);
}

struct private_page {
    struct folio *folio;
    struct idax_mapping *prepared_mapping;
    struct list_head resident_node;
    struct list_head reclaim_node;
    union {
        struct mutex lock; /* per-page access_mode 0/1 */
        struct idax_range_lock *range; /* logical chunk, access_mode 2 */
    } access;
    u64 offset;
    u64 sequence;
    u64 registered_offset;
    bool registered;
    bool prepared; /* owns an unused pool folio; excluded from file contents */
    unsigned long dirty_since;
    bool dirty;
    bool mapped_writable;
    bool mmap_retained; /* registered PFN, released after native references drain */
    bool reclaim_pending;
};

/* Reserved descriptors consume metadata, while their file slots stay shared.
 * All lookups and activation are serialized by the upper metadata lock. */
static struct private_page *private_lookup(struct idax_upper *u, unsigned long index)
{
    struct private_page *p = xa_load(&u->pages, index);
    return p && !p->prepared ? p : NULL;
}
#define for_each_private(u, index, p) \
    xa_for_each(&(u)->pages, index, p) if (!(p)->prepared)
#define for_each_dirty(u, index, p) \
    xa_for_each_marked(&(u)->pages, index, p, XA_MARK_0) if (!(p)->prepared)

bool idax_upper_has_page(struct idax_upper *u, u64 logical)
{
    return private_lookup(u, logical >> PAGE_SHIFT) != NULL;
}

static struct private_page *new_private(u64 offset)
{
    struct private_page *p = kzalloc(sizeof(*p), GFP_NOIO);
    if (!p)
        return NULL;
    /* Initialize the union's mutex here; publication selects its range lock. */
    mutex_init(&p->access.lock);
    INIT_LIST_HEAD(&p->resident_node);
    INIT_LIST_HEAD(&p->reclaim_node);
    p->offset = offset;
    return p;
}

static int store_private(struct idax_upper *u, unsigned long index, struct private_page *p)
{
    XA_STATE(xas, &u->pages, index);
    do {
        xas_lock(&xas);
        xas_store(&xas, p);
        if (u->resident)
            xas_set_mark(&xas, XA_MARK_0);
        xas_unlock(&xas);
    } while (xas_nomem(&xas, GFP_NOIO));
    return xas_error(&xas);
}

int idax_upper_prepare_slot(struct idax_upper *u, u64 logical)
{
    struct private_page *p;
    int ret;
    lockdep_assert_held_write(&u->lock);
    p = xa_load(&u->pages, logical >> PAGE_SHIFT);
    if (p)
        return p->prepared ? 0 : 1;
    p = new_private(logical);
    if (!p)
        return -ENOMEM;
    p->folio = idax_pool_alloc(u, logical);
    if (!p->folio) {
        kfree(p);
        u->transition.prepare_failures++;
        return -ENOMEM;
    }
    p->prepared = true;
    ret = store_private(u, logical >> PAGE_SHIFT, p);
    if (ret) {
        folio_put(p->folio);
        kfree(p);
        u->transition.prepare_failures++;
    } else
        u->prepared_count++;
    return ret;
}

u64 idax_upper_cancel_prepared(struct idax_upper *u, u64 start, u64 length)
{
    struct private_page *p;
    unsigned long index = start >> PAGE_SHIFT;
    unsigned long last = (start + length - 1) >> PAGE_SHIFT;
    u64 count = 0;

    lockdep_assert_held_write(&u->lock);
    while ((p = xa_find(&u->pages, &index, last, XA_PRESENT))) {
        if (p->prepared) {
            idax_unprepare_mapping(&p->prepared_mapping);
            xa_erase(&u->pages, index);
            folio_put(p->folio);
            kfree(p);
            u->prepared_count--;
            count++;
        }
        index++;
    }
    u->transition.cancelled += count;
    return count;
}

/* Metadata only: each chunk addresses 64 consecutive file pages. The folios
 * still have one owner in u->pages. A new upper starts with an empty cache. */
#define IDAX_CACHE_SHIFT 6
#define IDAX_CACHE_PAGES (1 << IDAX_CACHE_SHIFT)
static unsigned int read_batch_pages = 64;
static unsigned int access_mode = 2;
static bool access_stats;
static bool single_page = true;
module_param(single_page, bool, 0444);
MODULE_PARM_DESC(single_page, "Use the cached single-page user-buffer path");
static bool lookup_hint = true;
module_param(lookup_hint, bool, 0444);
MODULE_PARM_DESC(lookup_hint, "Use CPU-local file and chunk lookup hints");
static bool state_slab = true;
module_param(state_slab, bool, 0444);
MODULE_PARM_DESC(state_slab, "Allocate logical state chunks from a dedicated slab");
static bool direct_lock = true;
module_param(direct_lock, bool, 0444);
MODULE_PARM_DESC(direct_lock, "Use the published logical chunk lock pointer");
module_param(access_stats, bool, 0444);
MODULE_PARM_DESC(access_stats, "Collect cached access operation counters");
static int set_access_param(const char *val, const struct kernel_param *kp)
{
    unsigned int n;
    int ret = kstrtouint(val, 0, &n);
    if (ret)
        return ret;
    if (kp->arg == &read_batch_pages ? !n || n > 256 : n > 2)
        return -EINVAL;
    *(unsigned int *)kp->arg = n;
    return 0;
}
static const struct kernel_param_ops access_param_ops = {
    .set = set_access_param, .get = param_get_uint,
};
module_param_cb(read_batch_pages, &access_param_ops, &read_batch_pages, 0444);
module_param_cb(access_mode, &access_param_ops, &access_mode, 0444);
MODULE_PARM_DESC(read_batch_pages, "Maximum cached read batch in pages (1..256)");
MODULE_PARM_DESC(access_mode, "0: per-page statistics; 1: local statistics; 2: batched range access");
/* Stable until optional-cache retirement. Metadata changes hold u->lock and
 * private readers use acquire publication: NULL/NULL is unknown, shared !=
 * NULL is immutable, private !=
 * NULL is canonical RAM. Every file alias points at this same logical slot. */
struct page_state {
    u64 logical;
    struct private_page *private;
    const void *shared;
};
struct state_chunk {
    struct idax_range_lock access_lock;
    struct page_state pages[IDAX_CACHE_PAGES] ____cacheline_aligned_in_smp;
};
static struct kmem_cache *state_cache;

static int __init init_state_cache(void)
{
    state_cache = kmem_cache_create("idax_state_chunk", sizeof(struct state_chunk),
                                    0, SLAB_HWCACHE_ALIGN | SLAB_NO_MERGE, NULL);
    return state_cache ? 0 : -ENOMEM;
}
subsys_initcall(init_state_cache);

static void free_state_chunk(struct state_chunk *chunk)
{
    if (state_slab)
        kmem_cache_free(state_cache, chunk);
    else
        kfree(chunk);
}

static struct idax_range_lock *state_access_lock(struct page_state *state, u64 logical)
{
    unsigned int slot = (logical >> PAGE_SHIFT) & (IDAX_CACHE_PAGES - 1);
    struct state_chunk *chunk = container_of(state - slot, struct state_chunk, pages[0]);
    return &chunk->access_lock;
}

static void publish_private(struct page_state *state, struct private_page *p, u64 logical)
{
    /* access_mode is fixed at boot. Reuse the old per-page mutex storage so
     * direct lock lookup adds no bytes to either metadata entry. */
    if (access_mode == 2)
        p->access.range = state_access_lock(state, logical);
    WRITE_ONCE(state->shared, NULL);
    smp_store_release(&state->private, p);
}
struct file_chunk {
    struct page_state *pages[IDAX_CACHE_PAGES];
};

static struct page_state *page_state(struct idax_upper *u, u64 offset, bool create)
{
    unsigned long index = offset >> PAGE_SHIFT;
    struct state_chunk *c = xa_load(&u->states, index >> IDAX_CACHE_SHIFT);
    if (!c && create) {
        unsigned int i;
        c = state_slab ? (state_cache ? kmem_cache_zalloc(state_cache, GFP_NOIO) : NULL) :
                         kzalloc(sizeof(*c), GFP_NOIO);
        if (!c)
            return NULL;
        for (i = 0; i < IDAX_CACHE_PAGES; i++)
            c->pages[i].logical = ((index & ~(IDAX_CACHE_PAGES - 1UL)) + i) << PAGE_SHIFT;
        if (range_spin)
            rwlock_init(&c->access_lock.spin);
        else
            init_rwsem(&c->access_lock.sem);
        if (xa_err(xa_store(&u->states, index >> IDAX_CACHE_SHIFT, c, GFP_NOIO))) {
            free_state_chunk(c);
            return NULL;
        }
        u->cache_state_chunks++;
    }
    return c ? &c->pages[index & (IDAX_CACHE_PAGES - 1)] : NULL;
}
struct idax_file_cache {
    struct inode *inode;
    struct list_head retired;
    u64 cookie;
    struct xarray chunks;
    struct file_chunk *chunk_hint;
    pgoff_t chunk_index;
    unsigned int chunk_count;
};

/* Reserve only registry metadata for cached file offsets in this device
 * range. Activation rechecks the current file layout and supplies its PFN. */
int idax_upper_prepare_mappings(struct idax_upper *u, u64 start, u64 length)
{
    struct idax_file_cache *file;
    struct file_chunk *chunk;
    unsigned long inode_index, chunk_index;
    int ret;
    lockdep_assert_held_write(&u->lock);
    lockdep_assert_held(&u->mapping_lock);
    xa_for_each(&u->files, inode_index, file) {
        if (!mapping_mapped(file->inode->i_mapping))
            continue;
        xa_for_each(&file->chunks, chunk_index, chunk) {
            unsigned int slot;
            for (slot = 0; slot < IDAX_CACHE_PAGES; slot++) {
                struct page_state *state = chunk->pages[slot];
                struct private_page *p;
                if (!state || !state->shared || state->logical < start ||
                    state->logical - start >= length)
                    continue;
                p = xa_load(&u->pages, state->logical >> PAGE_SHIFT);
                if (!p || !p->prepared)
                    continue;
                ret = idax_prepare_mapping(u, file->inode->i_mapping,
                        (chunk_index << IDAX_CACHE_SHIFT) + slot, state->logical,
                        file->cookie, &p->prepared_mapping);
                if (ret)
                    return ret;
                ret = dax_idax_prepare(file->inode->i_mapping,
                        (chunk_index << IDAX_CACHE_SHIFT) + slot);
                if (ret)
                    return ret;
            }
        }
    }
    return 0;
}

/* Hints own no references. A saved gate protects every cached pointer until
 * use finishes, including after migration. Invalidation advances a globally
 * unique generation while all gates are held, before any metadata is freed;
 * pointer reuse across upper lifetimes cannot make an old hint valid. */
struct cache_hint {
    struct idax_upper *upper;
    u64 generation;
    struct inode *inode;
    u64 cookie;
    struct idax_file_cache *file;
    pgoff_t index;
    struct file_chunk *chunk;
};
static DEFINE_PER_CPU(struct cache_hint, cache_hints);
static atomic64_t cache_generation = ATOMIC64_INIT(0);

static void invalidate_hints(struct idax_upper *u)
{
    u->cache_generation = atomic64_inc_return(&cache_generation);
}

static struct file_chunk *lookup_chunk(struct idax_upper *u,
                                      struct inode *inode, u64 cookie,
                                      pgoff_t index)
{
    struct idax_file_cache *f = NULL;
    struct file_chunk *chunk;
    struct cache_hint *hint;

    if (lookup_hint) {
        preempt_disable();
        hint = this_cpu_ptr(&cache_hints);
        if (hint->upper == u && hint->generation == u->cache_generation &&
            hint->inode == inode && hint->cookie == cookie) {
            f = hint->file;
            if (hint->index == index) {
                chunk = hint->chunk;
                preempt_enable();
                return chunk;
            }
        }
        preempt_enable();
    }
    if (!f) {
        f = u->file_hint;
        if (!f || f->inode != inode)
            f = xa_load(&u->files, (unsigned long)inode);
        if (!f || f->cookie != cookie)
            return NULL;
    }
    chunk = f->chunk_hint;
    if (!chunk || f->chunk_index != index)
        chunk = xa_load(&f->chunks, index);
    /* Do not retain misses: publication may fill this range without retiring
     * any existing chunk, and therefore need not change the generation. */
    if (lookup_hint && chunk) {
        preempt_disable();
        hint = this_cpu_ptr(&cache_hints);
        *hint = (struct cache_hint) {
            .upper = u, .generation = u->cache_generation,
            .inode = inode, .cookie = cookie, .file = f,
            .index = index, .chunk = chunk,
        };
        preempt_enable();
    }
    return chunk;
}

static void free_chunks(struct idax_file_cache *f)
{
    struct file_chunk *c;
    unsigned long index;
    xa_for_each(&f->chunks, index, c)
        kfree(c);
    xa_destroy(&f->chunks);
    f->chunk_hint = NULL;
    f->chunk_count = 0;
}

static void clear_chunks(struct idax_upper *u, struct idax_file_cache *f)
{
    invalidate_hints(u);
    u->cache_file_chunks -= f->chunk_count;
    free_chunks(f);
}

/* Exclusive upper lock drains cached copies before releasing any slot. The
 * inode references move to a worker: iput may enter ext4 and submit writes. */
static void retire_cache(struct idax_upper *u)
{
    struct idax_file_cache *f;
    struct state_chunk *c;
    unsigned long index;

    invalidate_hints(u);
    u->file_hint = NULL;
    xa_for_each(&u->files, index, f) {
        u->cache_file_chunks -= f->chunk_count;
        list_add_tail(&f->retired, &u->cache_retired);
    }
    xa_destroy(&u->files);
    xa_for_each(&u->states, index, c)
        free_state_chunk(c);
    xa_destroy(&u->states);
    u->cache_files = u->cache_state_chunks = 0;
    u->cache_prune_cursor = 0;
    if (!list_empty(&u->cache_retired)) {
        u->cache_reclaiming = true;
        schedule_work(&u->cache_reclaim);
    }
}

static void reclaim_cache(struct work_struct *work)
{
    struct idax_upper *u = container_of(work, struct idax_upper, cache_reclaim);
    struct idax_file_cache *f, *next;
    unsigned int remaining;

    idax_upper_lock(u);
    remaining = u->cache_files;
    idax_upper_unlock(u);
    for (;;) {
        unsigned int scanned = 0;
        unsigned long index;
        LIST_HEAD(retired);

        idax_upper_lock(u);
        list_splice_init(&u->cache_retired, &retired);
        index = u->cache_prune_cursor;
        while (remaining && scanned++ < 64 && !u->quiesced) {
            f = xa_find(&u->files, &index, ULONG_MAX, XA_PRESENT);
            if (!f) {
                index = 0;
                remaining = 0;
                break;
            }
            remaining--;
            if (atomic_read(&f->inode->i_count) == 1) {
                invalidate_hints(u);
                xa_erase(&u->files, index);
                if (u->file_hint == f)
                    u->file_hint = NULL;
                u->cache_file_chunks -= f->chunk_count;
                u->cache_files--;
                list_add_tail(&f->retired, &retired);
            }
            if (!++index) {
                remaining = 0;
                break;
            }
        }
        u->cache_prune_cursor = index;
        if (u->quiesced)
            remaining = 0;
        idax_upper_unlock(u);

        list_for_each_entry_safe(f, next, &retired, retired) {
            list_del(&f->retired);
            free_chunks(f);
            iput(f->inode);
            kfree(f);
            cond_resched();
        }
        if (!remaining) {
            idax_upper_lock(u);
            if (list_empty(&u->cache_retired)) {
                u->cache_reclaiming = false;
                idax_upper_unlock(u);
                break;
            }
            idax_upper_unlock(u);
        }
        cond_resched();
    }
}

/* One sweep per tick, with at most 64 lookups per lock hold. The worker frees
 * detached chunks and inode references outside the upper locks. */
static void prune_file_cache(struct idax_upper *u)
{
    if (!u->cache_reclaiming && u->cache_files) {
        u->cache_reclaiming = true;
        schedule_work(&u->cache_reclaim);
    }
}

/* Cache metadata grows with accessed ranges; unused inodes are retired by the
 * background worker, without a size-triggered full reset. */
static bool cache_room(struct idax_upper *u)
{
    return u->resident && !u->quiesced;
}

/* Best-effort acceleration. Allocation failure leaves the regular path usable.
 * The caller holds u->lock and an inode lock that keeps the mapping valid. */
static void cache_state(struct idax_upper *u, struct address_space *mapping,
                        loff_t pos, u64 cookie, struct page_state *state)
{
    unsigned long key = (unsigned long)mapping->host;
    pgoff_t index = pos >> PAGE_SHIFT;
    struct idax_file_cache *f;
    struct file_chunk *c;
    f = u->file_hint;
    if (!f || f->inode != mapping->host)
        f = xa_load(&u->files, key);
    if (!f) {
        f = kzalloc(sizeof(*f), GFP_NOIO);
        if (!f)
            return;
        f->inode = igrab(mapping->host);
        if (!f->inode) { kfree(f); return; }
        xa_init(&f->chunks);
        f->cookie = cookie;
        if (xa_err(xa_store(&u->files, key, f, GFP_NOIO))) {
            iput(f->inode);
            kfree(f);
            return;
        }
        u->cache_files++;
    }
    u->file_hint = f;
    if (f->cookie != cookie) {
        clear_chunks(u, f);
        f->cookie = cookie;
    }
    c = f->chunk_hint;
    if (!c || f->chunk_index != index >> IDAX_CACHE_SHIFT)
        c = xa_load(&f->chunks, index >> IDAX_CACHE_SHIFT);
    if (!c) {
        c = kzalloc(sizeof(*c), GFP_NOIO);
        if (!c)
            return;
        if (xa_err(xa_store(&f->chunks, index >> IDAX_CACHE_SHIFT, c, GFP_NOIO))) {
            kfree(c);
            return;
        }
        u->cache_file_chunks++;
        f->chunk_count++;
    }
    f->chunk_hint = c;
    f->chunk_index = index >> IDAX_CACHE_SHIFT;
    c->pages[index & (IDAX_CACHE_PAGES - 1)] = state;
}

static void cache_page(struct idax_upper *u, struct address_space *mapping,
                       loff_t pos, u64 cookie, struct private_page *p)
{
    struct page_state *state;
    if (!cache_room(u))
        return;
    state = page_state(u, p->offset, true);
    if (!state)
        return;
    publish_private(state, p, p->offset);
    cache_state(u, mapping, pos, cookie, state);
}

/* Cache only resolved, immutable source pages, never holes or PENDING. The
 * initial private probe and source lookup ran before this lock: a concurrent
 * COW may have won meanwhile. Publish its canonical page in that case. */
void idax_upper_cache_shared(struct idax_upper *u, struct address_space *mapping,
                             loff_t pos, u64 cookie, u64 logical,
                             const void *address, size_t len)
{
    size_t within = offset_in_page(logical);
    if (!u->resident || offset_in_page(pos) != within)
        return;
    pos -= within;
    logical -= within;
    address -= within;
    len += within;
    idax_upper_lock(u);
    while (len) {
        struct page_state *state;
        if (!cache_room(u))
            break;
        state = page_state(u, logical, true);
        if (!state)
            break;
        state->private = private_lookup(u, logical >> PAGE_SHIFT);
        state->shared = state->private ? NULL : address;
        if (state->private)
            publish_private(state, state->private, logical);
        cache_state(u, mapping, pos, cookie, state);
        if (len <= PAGE_SIZE)
            break;
        len -= PAGE_SIZE;
        logical += PAGE_SIZE;
        pos += PAGE_SIZE;
        address += PAGE_SIZE;
    }
    idax_upper_unlock(u);
}

/* Unmount / epoch retirement: callers have drained file operations. Drop
 * inode references outside u->lock because eviction may issue block writes. */
void idax_upper_forget_files(struct idax_upper *u)
{
    if (!u)
        return;
    idax_upper_lock(u);
    retire_cache(u);
    idax_upper_unlock(u);
    flush_work(&u->cache_reclaim);
}

static void dirty_page(struct idax_upper *u, struct private_page *p)
{
    p->sequence++;
    if (!p->dirty) {
        p->dirty = true;
        p->dirty_since = jiffies;
        atomic64_inc(&u->dirty_count);
        xa_set_mark(&u->pages, p->offset >> PAGE_SHIFT, XA_MARK_0);
    }
}

/* One update per request avoids cross-CPU cacheline transfers. These counters
 * describe completed work; persistence and allocation retain exact state. */
static void account_access(struct idax_upper *u, const struct idax_access_counters *delta)
{
    struct idax_access_counters *s;
    if (!access_stats && !delta->read_bytes)
        return;
    preempt_disable();
    s = this_cpu_ptr(u->access_counters);
    s->read_bytes += delta->read_bytes;
    if (!access_stats)
        goto out;
#define ADD_ACCESS(name) s->name += delta->name
    ADD_ACCESS(cached_calls); ADD_ACCESS(upper_read_locks);
    ADD_ACCESS(range_read_locks); ADD_ACCESS(page_locks); ADD_ACCESS(private_pages);
    ADD_ACCESS(shared_bytes); ADD_ACCESS(copy_calls); ADD_ACCESS(snapshot_bytes);
    ADD_ACCESS(nofault_short);
#undef ADD_ACCESS
out:
    preempt_enable();
}

void idax_upper_access_counters(struct idax_upper *u, struct idax_access_counters *out)
{
    int cpu;
    *out = (struct idax_access_counters) { };
    for_each_possible_cpu(cpu) {
        const struct idax_access_counters *s = per_cpu_ptr(u->access_counters, cpu);
#define SUM_ACCESS(name) out->name += READ_ONCE(s->name)
        SUM_ACCESS(read_bytes); SUM_ACCESS(cached_calls); SUM_ACCESS(upper_read_locks);
        SUM_ACCESS(range_read_locks); SUM_ACCESS(page_locks); SUM_ACCESS(private_pages);
        SUM_ACCESS(shared_bytes); SUM_ACCESS(copy_calls); SUM_ACCESS(snapshot_bytes);
        SUM_ACCESS(nofault_short);
#undef SUM_ACCESS
    }
    out->read_bytes += atomic64_read(&u->read_bytes);
}

static __always_inline void account_read(struct idax_upper *u, size_t bytes)
{
    if (access_mode)
        this_cpu_add(u->access_counters->read_bytes, bytes);
    else
        atomic64_add(bytes, &u->read_bytes);
}

/* No user fault may recurse into inode/invalidate/upper locks. A short copy
 * advances only the copied prefix; the regular path handles the remainder. */
static __always_inline size_t copy_nofault(struct idax_upper *u, struct private_page *p,
                          unsigned int within, size_t size, struct iov_iter *iter,
                          bool write)
{
    size_t copied;
    void *bytes = folio_address(p->folio) + within;
    u64 copied_at = idax_mmap_profile && write ? ktime_get_ns() : 0;
    pagefault_disable();
    if (write)
        copied = copy_from_iter(bytes, size, iter);
    else
        copied = copy_to_iter(bytes, size, iter);
    pagefault_enable();
    if (idax_mmap_profile && write)
        idax_mmap_timing(u, ktime_get_ns() - copied_at, 0);
    if (copied && write)
        dirty_page(u, p);
    return copied;
}

static noinline ssize_t cached_rw_general(struct idax_upper *u, struct address_space *mapping,
                            loff_t pos, size_t len, struct iov_iter *iter, u64 cookie)
{
    struct idax_access_counters stats = { .cached_calls = 1 };
    size_t done = 0;
    ssize_t ret = 0;
    bool write = iov_iter_rw(iter) == WRITE;
    void *buffer = NULL;
    if (!u->resident || (write && !user_backed_iter(iter) && !iov_iter_is_kvec(iter)))
        return 0;
    /* A concurrent insertion can safely be missed. */
    if (!READ_ONCE(u->files.xa_head))
        return 0;
    if (write) {
        /* Mapped callers pass staged kernel input. The shared invalidate
         * lock excludes COW publication while an existing Q is updated. */
        filemap_invalidate_lock_shared(mapping);
        i_mmap_lock_read(mapping);
        if (mapping_mapped(mapping) && user_backed_iter(iter))
            goto unlock_mapping;
    }
    while (done < len) {
        struct file_chunk *chunk = NULL;
        pgoff_t chunk_index = 0;
        struct idax_range_lock *range = NULL;
        struct rw_semaphore *gate = &u->cache_gates[
            (unsigned int)raw_smp_processor_id() & (IDAX_CACHE_GATES - 1)].lock;
        struct private_page *locked_page = NULL;
        size_t batch_left = min_t(size_t, len - done,
            (access_mode == 2 ? read_batch_pages : 1) * PAGE_SIZE -
            offset_in_page(pos));
        bool stop = false;

        /* The saved shard fixes metadata and folio lifetime even if the task
         * migrates. Logical range locks synchronize every file alias. */
        down_read(gate);
        stats.upper_read_locks++;
        if (u->error) { ret = u->error; stop = true; goto unlock_upper; }
        while (batch_left) {
            pgoff_t index = pos >> PAGE_SHIFT;
            unsigned int within = offset_in_page(pos);
            size_t n = min_t(size_t, batch_left, PAGE_SIZE - within), copied;
            struct file_chunk *c;
            struct page_state *state;
            struct private_page *p;

            if (!chunk || chunk_index != index >> IDAX_CACHE_SHIFT) {
                chunk_index = index >> IDAX_CACHE_SHIFT;
                chunk = lookup_chunk(u, mapping->host, cookie, chunk_index);
            }
            c = chunk;
            if (!c || !(state = c->pages[index & (IDAX_CACHE_PAGES - 1)])) {
                stop = true;
                goto unlock_upper;
            }
            if (fatal_signal_pending(current)) {
                ret = -EINTR; stop = true; goto unlock_upper;
            }
            p = smp_load_acquire(&state->private);
            if (!p) {
                const void *address = READ_ONCE(state->shared);
                unsigned int slot = index & (IDAX_CACHE_PAGES - 1);
                if (write || !address) { stop = true; goto unlock_upper; }
                /* Shared sources already coalesce; preserve that path for
                 * every mode and release metadata before a faulting copy. */
                while (++slot < IDAX_CACHE_PAGES && n < len - done) {
                    struct page_state *next = c->pages[slot];
                    if (!next || smp_load_acquire(&next->private) || READ_ONCE(next->shared) != address + within + n)
                        break;
                    n += min_t(size_t, PAGE_SIZE, len - done - n);
                }
                if (range) { range_read_unlock(range); range = NULL; }
                up_read(gate);
                copied = _copy_mc_to_iter(address + within, n, iter);
                stats.copy_calls++;
                stats.shared_bytes += copied;
                done += copied;
                pos += copied;
                if (copied != n) { ret = -EFAULT; goto out; }
                goto next_batch;
            }
            if (!p->folio) { stop = true; goto unlock_upper; }
            if (access_mode == 2) {
                struct idax_range_lock *next = direct_lock ? p->access.range :
                                            state_access_lock(state, p->offset);
                if (range != next) {
                    if (range) {
                        if (write) range_write_unlock(range); else range_read_unlock(range);
                    }
                    range = next;
                    if (write)
                        range_write_lock(range);
                    else {
                        range_read_lock(range);
                        stats.range_read_locks++;
                    }
                }
            } else {
                mutex_lock(&p->access.lock);
                locked_page = p;
                stats.page_locks++;
            }
            stats.private_pages++;
            if (write || (user_backed_iter(iter) && !mapping_mapped(mapping))) {
                copied = copy_nofault(u, p, within, n, iter, write);
                stats.copy_calls++;
                if (!write) {
                    if (access_mode) stats.read_bytes += copied;
                    else atomic64_add(copied, &u->read_bytes);
                }
                done += copied;
                pos += copied;
                batch_left -= copied;
                if (copied != n)
                    stats.nofault_short++;
                if (copied == n || write) {
                    if (locked_page) {
                        mutex_unlock(&locked_page->access.lock);
                        locked_page = NULL;
                    }
                    if (copied != n) { stop = true; goto unlock_upper; }
                    continue;
                }
                within += copied;
                n -= copied;
            }
            /* An aliased or faulting destination consumes a stable snapshot
             * after releasing every cache/data lock. Reuse it for this call. */
            if (!buffer)
                buffer = kmalloc(PAGE_SIZE, range && range_spin ? GFP_ATOMIC : GFP_NOIO);
            if (!buffer) { ret = -ENOMEM; stop = true; goto unlock_upper; }
            memcpy(buffer, folio_address(p->folio) + within, n);
            stats.snapshot_bytes += n;
            if (locked_page) {
                mutex_unlock(&locked_page->access.lock);
                locked_page = NULL;
            }
            if (range) { range_read_unlock(range); range = NULL; }
            up_read(gate);
            copied = copy_to_iter(buffer, n, iter);
            stats.copy_calls++;
            if (access_mode) stats.read_bytes += copied;
            else atomic64_add(copied, &u->read_bytes);
            done += copied;
            pos += copied;
            if (copied != n) { ret = -EFAULT; goto out; }
            goto next_batch;
        }
unlock_upper:
        if (locked_page)
            mutex_unlock(&locked_page->access.lock);
        if (range) {
            if (write) range_write_unlock(range); else range_read_unlock(range);
        }
        up_read(gate);
        if (stop)
            break;
next_batch:
        if (access_mode == 2 && done < len)
            cond_resched();
    }
out:
unlock_mapping:
    if (write)
    {
        i_mmap_unlock_read(mapping);
        filemap_invalidate_unlock_shared(mapping);
    }
    kfree(buffer);
    account_access(u, &stats);
    return done ? done : ret;
}

/* A single-page hit has no batch, snapshot or diagnostic state to maintain.
 * The caller still owns the inode lock and DAX SRCU. The gate pins the lookup
 * result; every file alias takes the same logical content lock. A miss before
 * copying can retry the general path, but a copied prefix is never replayed. */
static ssize_t cached_rw_single(struct idax_upper *u, struct address_space *mapping,
                                loff_t pos, size_t len, struct iov_iter *iter,
                                u64 cookie)
{
    struct rw_semaphore *gate;
    struct idax_range_lock *range;
    struct file_chunk *chunk;
    struct page_state *state;
    struct private_page *p;
    pgoff_t index = pos >> PAGE_SHIFT;
    unsigned int within = offset_in_page(pos);
    bool write = iov_iter_rw(iter) == WRITE;
    ssize_t ret = 0;
    size_t copied;

    if (!u->resident || !READ_ONCE(u->files.xa_head))
        return 0;
    if (mapping_mapped(mapping))
        return -EAGAIN;
    if (write) {
        filemap_invalidate_lock_shared(mapping);
        i_mmap_lock_read(mapping);
        if (mapping_mapped(mapping))
            goto unlock_mapping;
    }
    gate = &u->cache_gates[(unsigned int)raw_smp_processor_id() &
                          (IDAX_CACHE_GATES - 1)].lock;
    down_read(gate);
    if (u->error) { ret = u->error; goto unlock_gate; }
    chunk = lookup_chunk(u, mapping->host, cookie, index >> IDAX_CACHE_SHIFT);
    if (!chunk || !(state = chunk->pages[index & (IDAX_CACHE_PAGES - 1)]))
        goto unlock_gate;
    if (fatal_signal_pending(current)) { ret = -EINTR; goto unlock_gate; }
    p = smp_load_acquire(&state->private);
    if (!p) {
        const void *address = READ_ONCE(state->shared);
        if (write || !address)
            goto unlock_gate;
        up_read(gate);
        copied = _copy_mc_to_iter(address + within, len, iter);
        return copied ? copied : -EFAULT;
    }
    if (!p->folio)
        goto unlock_gate;
    range = direct_lock ? p->access.range : state_access_lock(state, p->offset);
    if (write)
        range_write_lock(range);
    else
        range_read_lock(range);
    copied = copy_nofault(u, p, within, len, iter, write);
    if (!write && unlikely(copied != len)) {
        /* Faulting destinations consume a snapshot after dropping the cache
         * locks, just as in the batched path. Preserve any copied prefix. */
        size_t left = len - copied;
        void *buffer = kmalloc(left, range_spin ? GFP_ATOMIC : GFP_NOIO);
        if (buffer)
            memcpy(buffer, folio_address(p->folio) + within + copied, left);
        range_read_unlock(range);
        up_read(gate);
        if (buffer) {
            size_t tail = copy_to_iter(buffer, left, iter);
            copied += tail;
            ret = tail == left ? 0 : -EFAULT;
            kfree(buffer);
        } else
            ret = -ENOMEM;
        account_read(u, copied);
        return copied ? copied : ret;
    }
    if (write)
        range_write_unlock(range);
    else {
        range_read_unlock(range);
        account_read(u, copied);
    }
    ret = copied;
unlock_gate:
    up_read(gate);
unlock_mapping:
    if (write) {
        i_mmap_unlock_read(mapping);
        filemap_invalidate_unlock_shared(mapping);
    }
    return ret;
}

static ssize_t cached_first_write(struct idax_upper *, struct address_space *,
                                   loff_t, size_t, const void *, u64, struct iov_iter *);

static int cached_write_present(struct idax_upper *u, struct address_space *mapping,
                                  loff_t pos, size_t len, u64 cookie)
{
    struct rw_semaphore *gate = &u->cache_gates[
        (unsigned int)raw_smp_processor_id() & (IDAX_CACHE_GATES - 1)].lock;
    struct file_chunk *chunk;
    struct page_state *state;
    pgoff_t index = pos >> PAGE_SHIFT;
    int hit = 0;

    if (!u->resident || !READ_ONCE(u->files.xa_head))
        return 0;
    down_read(gate);
    chunk = lookup_chunk(u, mapping->host, cookie, index >> IDAX_CACHE_SHIFT);
    if (chunk && (state = chunk->pages[index & (IDAX_CACHE_PAGES - 1)])) {
        struct private_page *p = smp_load_acquire(&state->private);
        if (p && p->folio)
            hit = 1;
        else if (u->pool_dev && READ_ONCE(state->shared) &&
                 !offset_in_page(pos) && len == PAGE_SIZE)
            hit = 2;
    }
    up_read(gate);
    return hit;
}

ssize_t idax_upper_cached_rw(struct idax_upper *u, struct address_space *mapping,
                            loff_t pos, size_t len, struct iov_iter *iter, u64 cookie,
                            struct dax_write_buffer *buffer)
{
    ssize_t ret;

    if (iov_iter_rw(iter) == WRITE && user_backed_iter(iter) &&
        mapping_mapped(mapping)) {
        struct iov_iter staged;
        struct kvec vec;
        size_t copied;
        u64 copied_at;
        int kind;

        /* A full first write can copy directly into its unpublished page.
         * Existing pages and faulting input use a snapshot outside locks. */
        if (len > PAGE_SIZE)
            return 0;
        kind = cached_write_present(u, mapping, pos, len, cookie);
        if (!kind)
            return 0;
        if (kind == 2) {
            ret = cached_first_write(u, mapping, pos, len, NULL, cookie, iter);
            if (ret)
                return ret;
        }
        vec.iov_base = kmalloc(len, GFP_NOFS);
        if (!vec.iov_base)
            return -ENOMEM;
        copied_at = idax_mmap_profile ? ktime_get_ns() : 0;
        copied = copy_from_iter(vec.iov_base, len, iter);
        if (idax_mmap_profile)
            idax_mmap_timing(u, ktime_get_ns() - copied_at, 0);
        if (!copied) {
            kfree(vec.iov_base);
            return -EFAULT;
        }
        vec.iov_len = copied;
        iov_iter_kvec(&staged, ITER_SOURCE, &vec, 1, copied);
        ret = cached_rw_general(u, mapping, pos, copied, &staged, cookie);
        if (!ret)
            ret = cached_first_write(u, mapping, pos, copied, vec.iov_base, cookie, NULL);
        iov_iter_revert(iter, copied - max_t(ssize_t, ret, 0));
        if (!ret && buffer) {
            buffer->data = vec.iov_base;
            buffer->length = copied;
        } else {
            kfree(vec.iov_base);
        }
        return ret;
    }

    BUILD_BUG_ON(IDAX_CACHE_GATES & (IDAX_CACHE_GATES - 1));
    if (single_page && access_mode == 2 && !access_stats &&
        user_backed_iter(iter) && len <= PAGE_SIZE - offset_in_page(pos)) {
        ret = cached_rw_single(u, mapping, pos, len, iter, cookie);
        if (ret != -EAGAIN)
            return ret;
    }
    return cached_rw_general(u, mapping, pos, len, iter, cookie);
}

static void background_writeback(struct work_struct *work);
static int pressure_writeback(struct idax_upper *u);

/* Descriptors and file-cache references survive folio eviction. */
static unsigned int reclaim_clean(struct idax_upper *u, unsigned int budget)
{
    struct private_page *p, *next;
    unsigned int freed = 0;
    list_for_each_entry_safe(p, next, &u->resident_pages, resident_node) {
        if (p->dirty || p->mmap_retained || folio_ref_count(p->folio) != 1)
            continue;
        list_del_init(&p->resident_node);
        folio_put(p->folio);
        p->folio = NULL;
        u->resident_count--;
        u->evictions++;
        if (p->reclaim_pending) {
            list_del_init(&p->reclaim_node);
            p->reclaim_pending = false;
            u->lazy_pending--;
            u->lazy_released++;
        }
        if (++freed == budget)
            break;
    }
    return freed;
}

/* Caller holds the fault gate, upper lock and reference from upper_page. */
static void retain_private(struct idax_upper *u, struct private_page *p)
{
    p->mmap_retained = true;
    if (p->reclaim_pending) {
        list_del_init(&p->reclaim_node);
        p->reclaim_pending = false;
        u->lazy_pending--;
    }
}

void idax_upper_retain(struct idax_upper *u, u64 logical)
{
    retain_private(u, private_lookup(u, logical >> PAGE_SHIFT));
}

/* Caller owns fault_gate, upper and registry locks. PTE references are dropped
 * only after their native TLB teardown; in-flight faults cannot acquire a PFN. */
bool idax_upper_unretain(struct idax_upper *u, u64 logical, struct page *page)
{
    struct private_page *p = private_lookup(u, logical >> PAGE_SHIFT);
    if (!p || !p->folio || folio_page(p->folio, 0) != page ||
        folio_mapped(p->folio) || folio_ref_count(p->folio) != 1)
        return false;
    p->mmap_retained = false;
    p->mapped_writable = false;
    if (!p->reclaim_pending) {
        list_add_tail(&p->reclaim_node, &u->reclaim_pages);
        p->reclaim_pending = true;
        u->lazy_pending++;
    }
    return true;
}

static void reclaim_unmapped_clean(struct idax_upper *u, unsigned int budget)
{
    struct private_page *p, *next;
    unsigned int scanned = 0;
    list_for_each_entry_safe(p, next, &u->reclaim_pages, reclaim_node) {
        if (++scanned > budget)
            break;
        if (p->dirty || p->mmap_retained ||
            folio_ref_count(p->folio) != 1)
            continue;
        list_del_init(&p->reclaim_node);
        list_del_init(&p->resident_node);
        folio_put(p->folio);
        p->folio = NULL;
        p->reclaim_pending = false;
        u->resident_count--;
        u->lazy_pending--;
        u->evictions++;
        u->lazy_released++;
    }
}

/* Caller holds the upper write lock. Pressure I/O runs after dropping it. */
static int resident_room(struct idax_upper *u)
{
    if (!u->resident || u->resident_count < u->capacity)
        return 0;
    reclaim_clean(u, min_t(u64, 64, max_t(u64, 1, u->capacity / 16)));
    return u->resident_count < u->capacity ? 0 : -EAGAIN;
}

static void add_resident(struct idax_upper *u, struct private_page *p,
                         struct folio *folio)
{
    p->folio = folio;
    if (u->resident) {
        list_add_tail(&p->resident_node, &u->resident_pages);
        u->resident_count++;
        u->resident_peak = max(u->resident_peak, u->resident_count);
    }
}

static int load_private(struct idax_upper *u, struct private_page *p, bool read_old)
{
    struct folio *folio;
    struct bio *bio;
    int ret;
    if (u->error)
        return u->error;
    if (p->folio)
        return 0;
    ret = resident_room(u);
    if (ret)
        return ret;
    folio = idax_pool_alloc(u, p->offset);
    if (!folio)
        return -ENOMEM;
    if (read_old) {
        bio = bio_alloc(u->bdev, 1, REQ_OP_READ | REQ_SYNC, GFP_NOIO);
        bio->bi_iter.bi_sector = p->offset >> 9;
        __bio_add_page(bio, folio_page(folio, 0), PAGE_SIZE, 0);
        ret = submit_bio_wait(bio);
        bio_put(bio);
        if (ret) {
            folio_put(folio);
            return u->error = ret;
        }
        u->reloads++;
    }
    add_resident(u, p, folio);
    return 0;
}

static int pressure_locked(struct idax_upper *u, bool fault_context)
{
    int ret;
    idax_upper_unlock(u);
    /* No page/PFN has been selected for this fault yet. Its VMA and
     * invalidate lock keep the iomap valid. Let a writeback worker drain
     * its gate before waiting for writeback_lock, then retry selection. */
    if (fault_context)
        up_read(u->fault_gate);
    ret = pressure_writeback(u);
    if (fault_context)
        down_read(u->fault_gate);
    idax_upper_lock(u);
    return ret;
}

static int ensure_private(struct idax_upper *u, struct private_page *p,
                          bool fault_context)
{
    int ret;
    while ((ret = load_private(u, p, true)) == -EAGAIN) {
        ret = pressure_locked(u, fault_context);
        if (ret)
            return ret;
    }
    return ret;
}

static int submit_page(struct idax_upper *u, struct private_page *p,
                      struct folio *folio)
{
    struct bio *bio = bio_alloc(u->bdev, 1, REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
    int ret;
    bio->bi_iter.bi_sector = p->offset >> 9;
    __bio_add_page(bio, folio_page(folio, 0), PAGE_SIZE, 0);
    ret = submit_bio_wait(bio);
    bio_put(bio);
    return ret;
}

static int write_page(struct idax_upper *u, struct private_page *p,
                      struct folio *folio)
{
    int ret = submit_page(u, p, folio);
    if (ret)
        u->error = ret;
    else
        u->write_bytes += PAGE_SIZE;
    return ret;
}

struct idax_upper *idax_upper_open(dev_t dev, u64 max_pages)
{
    struct idax_upper *u = kvzalloc(sizeof(*u), GFP_KERNEL);
    int ret, i;
    if (!u)
        return ERR_PTR(-ENOMEM);
    init_rwsem(&u->lock);
    invalidate_hints(u);
    for (i = 0; i < IDAX_CACHE_GATES; i++) {
        init_rwsem(&u->cache_gates[i].lock);
        lockdep_set_class(&u->cache_gates[i].lock, &cache_gate_keys[i]);
    }
    u->access_counters = alloc_percpu(struct idax_access_counters);
    if (!u->access_counters) { ret = -ENOMEM; goto fail; }
    mutex_init(&u->writeback_lock);
    mutex_init(&u->durability_lock);
    mutex_init(&u->mapping_lock);
    mutex_init(&u->mapping_reclaim_lock);
    INIT_LIST_HEAD(&u->mappings);
    INIT_LIST_HEAD(&u->resident_pages);
    INIT_LIST_HEAD(&u->reclaim_pages);
    spin_lock_init(&u->candidate_lock);
    INIT_LIST_HEAD(&u->reclaim_candidates);
    hash_init(u->mapping_offsets);
    hash_init(u->mapping_pages);
    INIT_DELAYED_WORK(&u->writeback, background_writeback);
    INIT_WORK(&u->cache_reclaim, reclaim_cache);
    INIT_LIST_HEAD(&u->cache_retired);
    atomic64_set(&u->read_bytes, 0);
    xa_init(&u->pages);
    xa_init(&u->files);
    xa_init(&u->states);
    u->file = bdev_file_open_by_dev(dev, BLK_OPEN_READ | BLK_OPEN_WRITE,
                                   u, NULL);
    if (IS_ERR(u->file)) {
        ret = PTR_ERR(u->file);
        goto fail;
    }
    u->bdev = file_bdev(u->file);
    u->capacity = min_t(u64, bdev_nr_bytes(u->bdev) >> PAGE_SHIFT, max_pages);
    if (!u->capacity || bdev_logical_block_size(u->bdev) > PAGE_SIZE) {
        ret = -EINVAL;
        fput(u->file);
        goto fail;
    }
    return u;
fail:
    free_percpu(u->access_counters);
    kvfree(u);
    return ERR_PTR(ret);
}

void idax_upper_close(struct idax_upper *u)
{
    struct private_page *p;
    struct state_chunk *c;
    unsigned long index;
    if (!u)
        return;
    cancel_delayed_work_sync(&u->writeback);
    idax_forget_candidates(u);
    idax_forget(u);
    idax_upper_forget_files(u);
    xa_for_each(&u->states, index, c)
        free_state_chunk(c);
    xa_destroy(&u->states);
    xa_for_each(&u->pages, index, p) {
        if (p->folio)
            folio_put(p->folio);
        kfree(p);
    }
    xa_destroy(&u->pages);
    idax_pool_close(u);
    if (u->file)
        fput(u->file);
    free_percpu(u->access_counters);
    kvfree(u);
}

/* Quiesced controller only: no data path can use the old block writer again. */
void idax_upper_detach(struct idax_upper *u)
{
    cancel_delayed_work_sync(&u->writeback);
    idax_drop_indexes(u);
    if (u->file)
        fput(u->file);
    u->file = NULL;
    u->bdev = NULL;
}

/* Membership is monotonic within an epoch. Validate each new member once;
 * registration changes no data-path offset and remains valid across rewrites. */
void idax_upper_reset_registration(struct idax_upper *u)
{
    struct private_page *p;
    unsigned long index;
    if (!u) return;
    idax_upper_lock(u);
    for_each_private(u, index, p) p->registered = false;
    idax_upper_unlock(u);
}
int idax_upper_register(struct idax_upper *u, const struct idax_stage_range *r,
                        u32 count, u64 *added)
{
    u32 i;
    u64 n;
    struct private_page *p;
    int ret = -EINVAL;
    *added = 0;
    idax_upper_lock(u);
    for (i = 0; i < count; i++) {
        for (n = 0; n < r[i].extent.length; n += PAGE_SIZE) {
            p = private_lookup(u, (r[i].extent.logical + n) >> PAGE_SHIFT);
            if (!p || (p->registered && p->registered_offset != r[i].physical + n))
                goto out;
        }
    }
    for (i = 0; i < count; i++) {
        for (n = 0; n < r[i].extent.length; n += PAGE_SIZE) {
            p = private_lookup(u, (r[i].extent.logical + n) >> PAGE_SHIFT);
            if (!p->registered) { p->registered = true; (*added)++; }
            p->registered_offset = r[i].physical + n;
        }
    }
    ret = 0;
out:
    idax_upper_unlock(u);
    return ret;
}

int idax_upper_dump(struct idax_upper *u, struct idax_change *out, u32 count)
{
    struct private_page *p;
    unsigned long index;
    u32 n = 0;
    if (count < u->count)
        return -ENOSPC;
    for_each_private(u, index, p)
        out[n++] = (struct idax_change) { index << PAGE_SHIFT, p->offset };
    return n;
}

int idax_upper_memory_dump(struct idax_upper *u, struct idax_change *out, u32 count)
{
    struct private_page *p;
    unsigned long index;
    u32 n = 0;
    idax_upper_lock(u);
    if (count < u->count) {
        idax_upper_unlock(u);
        return -ENOSPC;
    }
    for_each_private(u, index, p)
        out[n++] = (struct idax_change) {
            index << PAGE_SHIFT, p->dirty || p->mapped_writable
        };
    idax_upper_unlock(u);
    return n;
}

int idax_upper_memory_blocks(struct idax_upper *u, struct idax_memory_block *out,
                             u32 capacity, u64 *revision)
{
    struct private_page *p;
    unsigned long index;
    u32 n = 0;
    int ret;
    idax_upper_lock(u);
    for_each_private(u, index, p) {
        u64 logical = (index & ~63UL) << PAGE_SHIFT;
        u64 bit = 1ULL << (index & 63);
        if (!n || out[n - 1].logical != logical) {
            if (n == capacity) {
                ret = -ENOSPC;
                goto out;
            }
            out[n++] = (struct idax_memory_block) { .logical = logical };
        }
        out[n - 1].members |= bit;
        if (p->dirty || p->mapped_writable)
            out[n - 1].dirty |= bit;
    }
    *revision = u->count;
    ret = n;
out:
    idax_upper_unlock(u);
    return ret;
}

void idax_upper_quiesce(struct idax_upper *u, bool quiesced)
{
    if (!quiesced) {
        mutex_lock(&u->mapping_lock);
        u->mapping_frozen = false;
        mutex_unlock(&u->mapping_lock);
    }
    mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    u->quiesced = quiesced;
    if (quiesced && u->pool_dev)
        idax_upper_cancel_prepared(u, 0, u->pool_length);
    if (!quiesced)
        u->io_frozen = false;
    if (quiesced && !u->lazy_handoff)
        retire_cache(u);
    if (quiesced && u->lazy_handoff) {
        struct idax_file_cache *f;
        unsigned long index;
        /* Closed unlinked files must finish ext4 eviction in P. Retaining
         * their cache reference until Q would leave an orphan in the cut. */
        xa_for_each(&u->files, index, f) {
            if (READ_ONCE(f->inode->i_nlink))
                continue;
            invalidate_hints(u);
            xa_erase(&u->files, index);
            if (u->file_hint == f)
                u->file_hint = NULL;
            u->cache_file_chunks -= f->chunk_count;
            u->cache_files--;
            list_add_tail(&f->retired, &u->cache_retired);
        }
        if (!list_empty(&u->cache_retired)) {
            u->cache_reclaiming = true;
            schedule_work(&u->cache_reclaim);
        }
    }
    idax_upper_unlock(u);
    mutex_unlock(&u->mapping_lock);
    /* PREPARE calls this before freeze_super. Dropping a deleted inode after
     * freeze could wait for the journal while INSTALL waits for this worker. */
    if (quiesced) {
        cancel_delayed_work_sync(&u->writeback);
        idax_forget_candidates(u);
        flush_work(&u->cache_reclaim);
        if (u->pool_dev)
            idax_cancel_prepared_mappings(u, 0, u->pool_length);
    }
    if (u->resident && !quiesced)
        schedule_delayed_work(&u->writeback, msecs_to_jiffies(100));
}

static int by_offset(const void *a, const void *b)
{
    const struct private_page *x = *(const struct private_page **)a;
    const struct private_page *y = *(const struct private_page **)b;
    return (x->offset > y->offset) - (x->offset < y->offset);
}

/* Resident offsets equal logical indices until detach/receipts. The dirty
 * xarray is already ordered, so reuse its cursor and submit bounded runs
 * without scanning clean pages, allocating a count-sized array or sorting. */
static int flush_quiesced_resident(struct idax_upper *u);

/* Only after PTE revocation: canonical pages cannot change behind our lock.
 * Submit contiguous physical runs together and clear the mmap write marker
 * after success. A later mmap write fault will set it again after an abort. */
static int flush_quiesced(struct idax_upper *u)
{
    struct private_page **pages, *p;
    unsigned long index;
    unsigned int count = 0, i = 0;
    int ret = 0;
    if (u->resident)
        return flush_quiesced_resident(u);
    pages = kvmalloc_array(u->count, sizeof(*pages), GFP_NOIO);
    if (!pages)
        return -ENOMEM;
    for_each_private(u, index, p)
        if (p->mapped_writable || p->dirty)
            pages[count++] = p;
    sort(pages, count, sizeof(*pages), by_offset, NULL);
    while (i < count) {
        unsigned int first = i, j;
        struct bio *bio = bio_alloc(u->bdev, min_t(unsigned int, count - i, 64),
                                    REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
        bio->bi_iter.bi_sector = pages[i]->offset >> 9;
        do {
            if (bio_add_page(bio, folio_page(pages[i]->folio, 0), PAGE_SIZE, 0)
                    != PAGE_SIZE)
                break;
            i++;
        } while (i < count && i - first < 64 &&
                 pages[i]->offset == pages[i - 1]->offset + PAGE_SIZE);
        ret = submit_bio_wait(bio);
        bio_put(bio);
        if (ret) {
            u->error = ret;
            break;
        }
        u->write_bytes += (i - first) * PAGE_SIZE;
        for (j = first; j < i; j++) {
            pages[j]->mapped_writable = pages[j]->dirty = false;
            if (u->resident)
                xa_clear_mark(&u->pages, pages[j]->offset >> PAGE_SHIFT, XA_MARK_0);
        }
    }
    kvfree(pages);
    return ret;
}

#define IDAX_WRITEBACK_BATCH 64
/* A bounded I/O window, with metadata held only for one 64-page snapshot.
 * 64 reproduces the previous submission schedule for controlled ablation. */
static unsigned int writeback_window_pages = 4096;
static int set_writeback_window(const char *val, const struct kernel_param *kp)
{
    unsigned int n;
    int ret = kstrtouint(val, 0, &n);
    if (ret)
        return ret;
    if (n < IDAX_WRITEBACK_BATCH || n > 4096 || n % IDAX_WRITEBACK_BATCH)
        return -EINVAL;
    *(unsigned int *)kp->arg = n;
    return 0;
}
static const struct kernel_param_ops writeback_window_ops = {
    .set = set_writeback_window, .get = param_get_uint,
};
module_param_cb(writeback_window_pages, &writeback_window_ops, &writeback_window_pages, 0444);
MODULE_PARM_DESC(writeback_window_pages, "Maximum outstanding writeback snapshot pages (64..4096)");

struct resident_snapshot {
    struct private_page *page;
    struct folio *scratch;
    unsigned long index;
    u64 sequence;
    struct bio *bio;
    struct completion done;
    int status;
    bool submitted;
};

static void snapshot_endio(struct bio *bio)
{
    struct resident_snapshot *slot = bio->bi_private;
    slot->status = blk_status_to_errno(bio->bi_status);
    complete(&slot->done);
}

/* Submit runs as soon as each small snapshot is ready. Multiple snapshots
 * stay in flight until the bounded window is full, amortizing virtio/NBD
 * completion latency without extending the metadata critical section. */
static int queue_snapshots(struct idax_upper *u,
                           struct resident_snapshot *batch, unsigned int n)
{
    struct blk_plug plug;
    unsigned int i = 0;
    int ret = 0;

    blk_start_plug(&plug);
    while (i < n) {
        unsigned int first = i;
        struct resident_snapshot *slot = &batch[first];
        struct bio *bio = bio_alloc(u->bdev, n - i,
                                    REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
        if (!bio) { ret = -ENOMEM; break; }
        bio->bi_iter.bi_sector = slot->page->offset >> 9;
        do {
            __bio_add_page(bio, folio_page(batch[i].scratch, 0), PAGE_SIZE, 0);
            batch[i].submitted = true;
            i++;
        } while (i < n && batch[i].index == batch[i - 1].index + 1);
        init_completion(&slot->done);
        slot->status = 0;
        slot->bio = bio;
        bio->bi_private = slot;
        bio->bi_end_io = snapshot_endio;
        submit_bio(bio);
    }
    blk_finish_plug(&plug);
    idax_upper_lock(u);
    u->wb.source[u->wb_source].submitted_pages += i;
    u->wb.queued_pages += i;
    idax_upper_unlock(u);
    return ret;
}

static int wait_snapshots(struct resident_snapshot *batch, unsigned int n)
{
    unsigned int i;
    int ret = 0;
    for (i = 0; i < n; i++) {
        struct resident_snapshot *slot = &batch[i];
        if (!slot->bio)
            continue;
        wait_for_completion(&slot->done);
        if (slot->status)
            ret = slot->status;
        {
            unsigned int j = i + 1;
            while (j < n && !batch[j].bio) {
                batch[j].status = slot->status;
                j++;
            }
        }
        bio_put(slot->bio);
        slot->bio = NULL;
    }
    return ret;
}

/* writeback_lock orders snapshots; durability_lock orders device fences. Scratch folios
 * remain alive until all BIOs complete; only unchanged sequences become clean.
 * Writable mappings are revoked under fault_gate before copying each batch. */
static int flush_resident(struct idax_upper *u, unsigned int budget, bool stable,
                          unsigned long first, unsigned long last)
{
    struct resident_snapshot *batch;
    unsigned long index = budget == UINT_MAX ? first : u->writeback_cursor;
    unsigned int window = min(writeback_window_pages, budget);
    unsigned int slots = DIV_ROUND_UP(window, IDAX_WRITEBACK_BATCH);
    unsigned int counts[4096 / IDAX_WRITEBACK_BATCH] = {0};
    unsigned int count = 0, allocated = 0, head = 0, tail = 0, pending = 0;
    u64 snapshot_ns = 0, submit_ns = 0, bio_wait_ns = 0, tick;
    bool exhausted = false;
    int ret = 0;

    down_write(&u->lock);
    ret = u->error;
    if (ret || !atomic64_read(&u->dirty_count)) {
        up_write(&u->lock);
        return ret;
    }
    up_write(&u->lock);
    batch = kcalloc(slots * IDAX_WRITEBACK_BATCH, sizeof(*batch), GFP_NOIO);
    if (!batch) return -ENOMEM;
    /* Complete one group before reusing its slots. Other groups stay in flight.
     * Each snapshot retains its page sequence until completion. */
    while (!exhausted || pending) {
        unsigned int n, i, first_slot;
        int io_ret;
        while (!exhausted && pending < slots && count < budget) {
            unsigned int n = tail * IDAX_WRITEBACK_BATCH;
            struct private_page *p;
            unsigned int nr = 0, end;
            bool mapped = false;

            tick = ktime_get_ns();

            down_write(&u->lock);
            ret = u->error;
            /* Cached copies change dirty marks under xa_lock while metadata
             * stays stable under u->lock. Snapshot the marks with both locks. */
            xa_lock(&u->pages);
            while (!ret && nr < min_t(unsigned int, IDAX_WRITEBACK_BATCH, budget - count) &&
                   (p = xa_find(&u->pages, &index, last, XA_MARK_0))) {
                unsigned long selected = index++;
                if (p->prepared)
                    continue;
                batch[n + nr].page = p;
                batch[n + nr++].index = selected;
            }
            xa_unlock(&u->pages);
            up_write(&u->lock);
            if (ret || !nr) {
                exhausted = true;
                break;
            }
            end = n + nr;
            while (!stable && allocated < end) {
                batch[allocated].scratch = folio_alloc(GFP_NOIO, 0);
                if (!batch[allocated].scratch) { ret = -ENOMEM; break; }
                allocated++;
            }
            if (ret) {
                exhausted = true;
                break;
            }
            idax_upper_lock(u);
            for (i = n; !stable && i < end; i++)
                mapped |= batch[i].page->mapped_writable;
            if (mapped) {
                u64 started = ktime_get_ns();
                idax_upper_unlock(u);
                down_write(u->fault_gate);
                for (i = n; i < end; i++)
                    idax_wrprotect(u, folio_page(batch[i].page->folio, 0));
                idax_upper_lock(u);
                u->wb.wrprotect_pages += nr;
                u->wb.wrprotect_ns += ktime_get_ns() - started;
            }
            for (i = n; i < end; i++) {
                p = batch[i].page;
                if (stable) {
                    batch[i].scratch = p->folio;
                    folio_get(p->folio);
                } else
                    memcpy(folio_address(batch[i].scratch), folio_address(p->folio), PAGE_SIZE);
                batch[i].submitted = false;
                batch[i].sequence = p->sequence;
                p->mapped_writable = false;
            }
            idax_upper_unlock(u);
            if (mapped)
                up_write(u->fault_gate);
            snapshot_ns += ktime_get_ns() - tick;
            tick = ktime_get_ns();
            ret = queue_snapshots(u, batch + n, nr);
            submit_ns += ktime_get_ns() - tick;
            counts[tail] = nr;
            count += nr;
            pending++;
            tail = (tail + 1) % slots;
            if (ret) {
                exhausted = true;
                break;
            }
        }
        if (count == budget)
            exhausted = true;
        if (!pending)
            break;
        first_slot = head * IDAX_WRITEBACK_BATCH;
        n = counts[head];
        /* Drain on every exit, including allocation or submission errors. */
        tick = ktime_get_ns();
        io_ret = wait_snapshots(batch + first_slot, n);
        bio_wait_ns += ktime_get_ns() - tick;
        if (io_ret)
            ret = io_ret;
        idax_upper_lock(u);
        /* Allocation pressure is retryable. Only completed device errors
         * latch the upper error; partially submitted pages stay dirty. */
        if (io_ret)
            u->error = io_ret;
        {
            for (i = 0; i < n; i++) {
                struct private_page *p = batch[first_slot + i].page;
                if (!batch[first_slot + i].submitted)
                    continue;
                u->wb.queued_pages--;
                if (batch[first_slot + i].status)
                    continue;
                u->write_bytes += PAGE_SIZE;
                u->wb.source[u->wb_source].completed_pages++;
                if (p->sequence == batch[first_slot + i].sequence) {
                    p->dirty = false;
                    atomic64_dec(&u->dirty_count);
                    xa_clear_mark(&u->pages, batch[first_slot + i].index, XA_MARK_0);
                } else
                    u->wb.source[u->wb_source].redirtied_pages++;
            }
        }
        idax_upper_unlock(u);
        if (stable)
            for (i = 0; i < n; i++)
                folio_put(batch[first_slot + i].scratch);
        pending--;
        head = (head + 1) % slots;
        if (ret)
            exhausted = true;
        cond_resched();
    }
    if (budget != UINT_MAX)
        u->writeback_cursor = count == budget ? index : 0;
    while (allocated)
        folio_put(batch[--allocated].scratch);
    kfree(batch);
    idax_upper_lock(u);
    u->wb.source[u->wb_source].snapshot_ns += snapshot_ns;
    u->wb.source[u->wb_source].submit_ns += submit_ns;
    u->wb.source[u->wb_source].bio_wait_ns += bio_wait_ns;
    idax_upper_unlock(u);
    return ret;
}

static int flush_quiesced_resident(struct idax_upper *u)
{
    int ret;
    bool stable = READ_ONCE(u->io_frozen);
    idax_upper_unlock(u);
    /* freeze_super may still issue journal/block writes after applications
     * stop. Until that phase and io_queue drain, snapshots remain necessary. */
    ret = flush_resident(u, UINT_MAX, stable, 0, ULONG_MAX);
    idax_upper_lock(u);
    return ret;
}

/* All counters except dirty_count are updated at batch boundaries under the
 * metadata gate. This keeps per-copy accounting off the shared cacheline. */
static u64 writeback_begin(struct idax_upper *u, unsigned int source, u64 queued)
{
    u64 now = ktime_get_ns();
    idax_upper_lock(u);
    u->wb_source = source;
    u->wb.source[source].rounds++;
    u->wb.source[source].wait_ns += now - queued;
    u->wb.source[source].last_start_ns = now;
    idax_upper_unlock(u);
    return now;
}

static void writeback_end(struct idax_upper *u, u64 started, int ret)
{
    u64 now = ktime_get_ns();
    idax_upper_lock(u);
    u->wb.source[u->wb_source].work_ns += now - started;
    u->wb.source[u->wb_source].last_end_ns = now;
    if (ret)
        u->wb.source[u->wb_source].errors++;
    idax_upper_unlock(u);
}

/* Reclaim pressure can arrive inside a mmap fault holding fault_gate shared.
 * Only unretained pages with no native references are copied under upper write
 * lock, and written without taking the fault gate. Any later fault/write
 * increments the sequence, so its new bytes cannot be cleared by old I/O. */
static int pressure_writeback(struct idax_upper *u)
{
    struct resident_snapshot *batch = NULL;
    struct private_page *p;
    struct bio *bio;
    unsigned long index = 0;
    unsigned int n = 0, i;
    u64 started = ktime_get_ns();
    int ret = 0;

    if (fatal_signal_pending(current))
        return -EINTR;
    idax_reclaim_mappings(u, true);
    mutex_lock(&u->writeback_lock);
    started = writeback_begin(u, IDAX_WB_PRESSURE, started);
    idax_upper_lock(u);
    if (u->error) { ret = u->error; goto unlock; }
    if (!resident_room(u))
        goto unlock;
    batch = kcalloc(IDAX_WRITEBACK_BATCH, sizeof(*batch), GFP_NOIO);
    if (!batch) { ret = -ENOMEM; goto unlock; }
    for_each_dirty(u, index, p) {
        if (p->mmap_retained || folio_ref_count(p->folio) != 1)
            continue;
        if (n && index != batch[n - 1].index + 1)
            break;
        batch[n].scratch = folio_alloc(GFP_NOIO, 0);
        if (!batch[n].scratch) { ret = -ENOMEM; goto unlock; }
        batch[n].page = p;
        batch[n].index = index;
        batch[n].sequence = p->sequence;
        memcpy(folio_address(batch[n].scratch), folio_address(p->folio), PAGE_SIZE);
        if (++n == IDAX_WRITEBACK_BATCH)
            break;
    }
    if (!n) { ret = -ENOSPC; goto unlock; }
    u->wb.source[IDAX_WB_PRESSURE].submitted_pages += n;
    u->wb.queued_pages += n;
    idax_upper_unlock(u);
    bio = bio_alloc(u->bdev, n, REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
    bio->bi_iter.bi_sector = batch[0].page->offset >> 9;
    for (i = 0; i < n; i++)
        __bio_add_page(bio, folio_page(batch[i].scratch, 0), PAGE_SIZE, 0);
    ret = submit_bio_wait(bio);
    bio_put(bio);
    idax_upper_lock(u);
    u->wb.queued_pages -= n;
    if (ret)
        u->error = ret;
    else {
        u->write_bytes += n * PAGE_SIZE;
        u->pressure_write_pages += n;
        u->wb.source[IDAX_WB_PRESSURE].completed_pages += n;
        for (i = 0; i < n; i++) {
            p = batch[i].page;
            if (p->sequence == batch[i].sequence) {
                p->dirty = false;
                atomic64_dec(&u->dirty_count);
                xa_clear_mark(&u->pages, batch[i].index, XA_MARK_0);
            } else
                u->wb.source[IDAX_WB_PRESSURE].redirtied_pages++;
        }
        reclaim_clean(u, IDAX_WRITEBACK_BATCH);
        ret = u->error;
    }
unlock:
    idax_upper_unlock(u);
    writeback_end(u, started, ret);
    mutex_unlock(&u->writeback_lock);
    for (i = 0; i < n; i++)
        folio_put(batch[i].scratch);
    kfree(batch);
    cond_resched();
    return ret;
}

/* Device FLUSH is serialized separately from page snapshots. Concurrent
 * fsync waiters reuse a fence that already covers their completed data, while
 * unrelated writers/background batches continue during host persistence. */
static int durable_through(struct idax_upper *u, u64 target)
{
    u64 submitted, started;
    int ret;
    mutex_lock(&u->durability_lock);
    idax_upper_lock(u);
    ret = u->error;
    if (ret || (u->flush_valid && u->durable_bytes >= target))
        goto out;
    submitted = u->write_bytes;
    started = ktime_get_ns();
    idax_upper_unlock(u);
    ret = blkdev_issue_flush(u->bdev);
    idax_upper_lock(u);
    u->flushes++;
    u->wb.flush_ns += ktime_get_ns() - started;
    if (ret)
        u->error = ret;
    else {
        u->durable_bytes = submitted;
        u->flush_valid = true;
    }
out:
    idax_upper_unlock(u);
    mutex_unlock(&u->durability_lock);
    return ret;
}

int idax_upper_flush(struct idax_upper *u)
{
    struct private_page *p;
    unsigned long index;
    int ret;
    u64 target = 0;
    u64 started = ktime_get_ns();
    mutex_lock(&u->writeback_lock);
    started = writeback_begin(u, READ_ONCE(u->quiesced) ?
                              IDAX_WB_CHECKPOINT : IDAX_WB_FSYNC, started);
    idax_upper_lock(u);
    ret = u->error;
    if (ret)
        goto out;
    if (u->quiesced)
        ret = flush_quiesced(u);
    else if (u->resident) {
        idax_upper_unlock(u);
        ret = flush_resident(u, UINT_MAX, false, 0, ULONG_MAX);
        idax_upper_lock(u);
    } else {
        /* Preserve the legacy A9-A13 synchronous mode. */
        for_each_private(u, index, p) {
            struct folio *scratch;
            if (ret || !p->mapped_writable)
                continue;
            scratch = folio_alloc(GFP_NOIO, 0);
            if (!scratch) { ret = -ENOMEM; break; }
            memcpy(folio_address(scratch), folio_address(p->folio), PAGE_SIZE);
            ret = write_page(u, p, scratch);
            folio_put(scratch);
        }
    }
out:
    target = u->write_bytes;
    idax_upper_unlock(u);
    writeback_end(u, started, ret);
    mutex_unlock(&u->writeback_lock);
    return ret ?: durable_through(u, target);
}

int idax_upper_sync_range(struct idax_upper *u, u64 offset, u64 length, bool sync)
{
    u64 started = ktime_get_ns(), target;
    int ret = 0;
    if (!u->resident)
        return idax_upper_flush(u);
    mutex_lock(&u->writeback_lock);
    started = writeback_begin(u, IDAX_WB_FSYNC, started);
    if (length)
        ret = flush_resident(u, UINT_MAX, false, offset >> PAGE_SHIFT,
                             (offset + length - 1) >> PAGE_SHIFT);
    idax_upper_lock(u);
    target = u->write_bytes;
    if (!ret)
        ret = u->error;
    idax_upper_unlock(u);
    writeback_end(u, started, ret);
    mutex_unlock(&u->writeback_lock);
    return ret ?: (sync ? durable_through(u, target) : 0);
}

static bool background_enabled = true;
static unsigned int background_mib_per_sec = 64;
module_param(background_enabled, bool, 0644);
module_param(background_mib_per_sec, uint, 0644);
MODULE_PARM_DESC(background_enabled, "Enable background data writeback (ablation only)");
MODULE_PARM_DESC(background_mib_per_sec, "Background rate below dirty high water (1..4096 MiB/s)");

/* Bound each pass to at most 8,192 pages. Use recent completion speed to aim
 * at 20 ms of I/O. Below high water, pace batches to avoid repeatedly copying
 * hot overwrites and contending with foreground cache readers. Above 50% dirty
 * capacity drain at device speed until below 25%; pressure/fsync are uncapped. */
static void background_writeback(struct work_struct *work)
{
    struct idax_upper *u = container_of(to_delayed_work(work), struct idax_upper, writeback);
    u64 started = ktime_get_ns(), before, redirtied, dirty, completed, elapsed;
    u64 rate_limit = (u64)clamp(READ_ONCE(background_mib_per_sec), 1U, 4096U) * 256;
    unsigned int budget, delay = 100;
    int ret = 0;
    if (!READ_ONCE(u->quiesced))
        idax_reclaim_mappings(u, false);
    mutex_lock(&u->writeback_lock);
    started = writeback_begin(u, IDAX_WB_BACKGROUND, started);
    /* Recopying a fast overwrite stream usually produces another stale
     * snapshot. Coalesce these writes longer, while explicit sync/pressure
     * retain their independent progress and high water overrides pacing. */
    if (u->background_redirty >= 10)
        rate_limit = max_t(u64, rate_limit / 4, 256);
    dirty = atomic64_read(&u->dirty_count);
    if (dirty >= max_t(u64, u->capacity / 2, 1))
        u->background_pressure = true;
    else if (dirty <= u->capacity / 4)
        u->background_pressure = false;
    budget = clamp_t(u64, min(dirty, max_t(u64, writeback_window_pages,
                                          u->background_rate / 50)),
                     writeback_window_pages, 8192);
    if (!u->background_pressure)
        budget = min_t(u64, budget, max_t(u64, writeback_window_pages, rate_limit / 50));
    before = u->wb.source[IDAX_WB_BACKGROUND].completed_pages;
    redirtied = u->wb.source[IDAX_WB_BACKGROUND].redirtied_pages;
    if (!READ_ONCE(u->quiesced) && READ_ONCE(background_enabled))
        ret = flush_resident(u, budget, false, 0, ULONG_MAX);
    completed = u->wb.source[IDAX_WB_BACKGROUND].completed_pages - before;
    redirtied = u->wb.source[IDAX_WB_BACKGROUND].redirtied_pages - redirtied;
    if (completed)
        u->background_redirty = (3 * u->background_redirty +
                                div64_u64(redirtied * 100, completed)) / 4;
    elapsed = max_t(u64, ktime_get_ns() - started, 1);
    u->background_rate = div64_u64(completed * NSEC_PER_SEC, elapsed);
    idax_upper_lock(u);
    if (!u->quiesced) {
        reclaim_unmapped_clean(u, 8192);
        prune_file_cache(u);
        if (!ret && READ_ONCE(background_enabled) && atomic64_read(&u->dirty_count)) {
            delay = 1;
            if (!u->background_pressure) {
                u64 period = div64_u64(completed * NSEC_PER_SEC, rate_limit);
                if (period > elapsed)
                    delay = clamp_t(u64, DIV_ROUND_UP_ULL(period - elapsed, NSEC_PER_MSEC), 1, 1000);
            }
        }
    }
    idax_upper_unlock(u);
    writeback_end(u, started, ret);
    mutex_unlock(&u->writeback_lock);
    if (!READ_ONCE(u->quiesced))
        schedule_delayed_work(&u->writeback, msecs_to_jiffies(delay));
}

int idax_upper_resident(struct idax_upper *u, u64 capacity)
{
    if (!capacity || capacity > u->capacity || u->count)
        return -EINVAL;
    u->capacity = capacity;
    u->resident = true;
    schedule_delayed_work(&u->writeback, msecs_to_jiffies(100));
    return 0;
}

/* Trusted controller supplies the final OverlayBD locations while detached.
 * Validate the complete logical set before modifying any expected offset. */
int idax_upper_receipts(struct idax_upper *u, const struct idax_change *in, u32 count)
{
    struct private_page *p;
    unsigned long index;
    u32 n = 0;
    if (!u->resident || u->file || count != u->count)
        return -EINVAL;
    for_each_private(u, index, p) {
        if (in[n].logical != (index << PAGE_SHIFT) ||
            (in[n].offset != U64_MAX && !PAGE_ALIGNED(in[n].offset)))
            return -EINVAL;
        n++;
    }
    n = 0;
    for_each_private(u, index, p)
        p->offset = in[n++].offset;
    return 0;
}

/* Publish only a complete, successfully written page. Fresh whole pages may
 * copy no-fault input; staged rewrites retain the canonical page on error.
 * Media errors poison the upper: a failed in-place write may have reached disk. */
static int __update_locked_source(struct idax_upper *u, u64 offset, size_t size,
                  const void *buffer, idax_lower_read lower, void *context,
                  struct iov_iter *source, struct page_state *known_state, u64 *copy_ns)
{
    unsigned long index = offset >> PAGE_SHIFT;
    unsigned int within = offset_in_page(offset);
    struct private_page *p = xa_load(&u->pages, index);
    struct folio *scratch;
    void *bytes;
    bool reserved = p && p->prepared;
    bool fresh = !p || reserved;
    size_t copied = 0;
    u64 tick;
    int ret;

    if (u->error)
        return u->error;
    if (source && (!fresh || within || size != PAGE_SIZE))
        return -EAGAIN;
    if (fresh && !u->resident && u->count == u->capacity)
        return -ENOSPC;
    /* User input is already staged and resident updates cannot fail media
     * I/O here. Reuse the canonical folio instead of allocating/copying a
     * whole temporary page for every small rewrite or journal update. */
    if (!fresh && u->resident) {
        ret = load_private(u, p, within || size != PAGE_SIZE);
        if (ret)
            return ret;
        bytes = folio_address(p->folio) + within;
        tick = idax_mmap_profile ? ktime_get_ns() : 0;
        if (buffer)
            memcpy(bytes, buffer, size);
        else
            memset(bytes, 0, size);
        if (idax_mmap_profile)
            *copy_ns += ktime_get_ns() - tick;
        dirty_page(u, p);
        return 0;
    }
    ret = resident_room(u);
    if (ret)
        return ret;
    /* Every byte is initialized below, either from the lower/current page
     * or by the full-page update; an additional zero-fill is unnecessary. */
    /* Transfer the preparation reference at publication. Failed fills leave
     * it owned by the prepared descriptor and can safely overwrite it again. */
    scratch = reserved ? p->folio : idax_pool_alloc(u, offset);
    if (!reserved)
        u->transition.unprepared++;
    if (!scratch)
        return -ENOMEM;
    bytes = folio_address(scratch);
    if (within || size != PAGE_SIZE) {
        if (!fresh)
            memcpy(bytes, folio_address(p->folio), PAGE_SIZE);
        else {
            ret = lower(context, offset & PAGE_MASK, bytes, PAGE_SIZE);
            if (ret)
                goto free_scratch;
            u->cow_bytes += PAGE_SIZE;
            u->transition.old_bytes += PAGE_SIZE;
        }
    }
    tick = idax_mmap_profile ? ktime_get_ns() : 0;
    if (source) {
        /* A fresh unpublished pool page cannot alias the source. Faulting
         * input is retried outside the mapping locks through staged I/O. */
        pagefault_disable();
        copied = copy_from_iter(bytes, size, source);
        pagefault_enable();
        if (copied != size) {
            if (idax_mmap_profile)
                *copy_ns += ktime_get_ns() - tick;
            ret = -EAGAIN;
            goto free_scratch;
        }
    } else if (buffer) {
        memcpy(bytes + within, buffer, size);
    } else {
        memset(bytes + within, 0, size);
    }
    if (idax_mmap_profile)
        *copy_ns += ktime_get_ns() - tick;
    if (fresh && !reserved) {
        p = new_private(u->resident ? offset & PAGE_MASK : u->count << PAGE_SHIFT);
        if (!p) {
            ret = -ENOMEM;
            goto free_scratch;
        }
        ret = store_private(u, index, p);
        if (ret) {
            kfree(p);
            goto free_scratch;
        }
    }
    ret = u->resident ? 0 : write_page(u, p, scratch);
    if (ret) {
        u->error = ret;
        if (fresh && !reserved) {
            xa_erase(&u->pages, index);
            kfree(p);
        }
        goto free_scratch;
    }
    if (fresh) {
        struct page_state *state;
        if (reserved) {
            p->prepared = false;
            u->prepared_count--;
            u->transition.consumed++;
        }
        add_resident(u, p, scratch);
        u->count++;
        if (u->resident) {
            p->dirty = true;
            p->dirty_since = jiffies;
            p->sequence = 1;
            atomic64_inc(&u->dirty_count);
        }
        /* This is the only shared -> private publication site, used by
         * syscall, mmap, zero and block I/O. Existing cached aliases change
         * together before releasing u->lock; no lookup invalidation sweep. */
        state = known_state ?: page_state(u, offset, false);
        if (state) {
            publish_private(state, p, offset);
        }
    } else {
        memcpy(folio_address(p->folio), bytes, PAGE_SIZE);
        folio_put(scratch);
    }
    if (u->resident) {
        if (!fresh)
            dirty_page(u, p);
    } else {
        p->sequence++;
        p->dirty = false;
    }
    return 0;
free_scratch:
    if (source && copied)
        iov_iter_revert(source, copied);
    if (reserved)
        u->transition.fill_retries++;
    else
        folio_put(scratch);
    return ret;
}

static int update_locked_source(struct idax_upper *u, u64 offset, size_t size,
                  const void *buffer, idax_lower_read lower, void *context,
                  struct iov_iter *source, struct page_state *known_state)
{
    u64 copy_ns = 0, started = idax_mmap_profile ? ktime_get_ns() : 0;
    int ret = __update_locked_source(u, offset, size, buffer, lower, context,
                                     source, known_state, &copy_ns);
    if (idax_mmap_profile)
        idax_mmap_timing(u, copy_ns, ktime_get_ns() - started - copy_ns);
    return ret;
}

static int update_locked(struct idax_upper *u, u64 offset, size_t size,
                  const void *buffer, idax_lower_read lower, void *context)
{
    return update_locked_source(u, offset, size, buffer, lower, context, NULL, NULL);
}

/* invalidate_lock and fault_gate protect the caller's PTE publication.
 * Input is kernel memory staged before either lock. */
ssize_t idax_upper_write_mapped(struct idax_upper *u, u64 offset,
                               const void *buffer, size_t size,
                               idax_lower_read lower, void *context,
                               struct address_space *mapping, loff_t pos,
                               u64 cookie, struct page **pages, bool *invalidate)
{
    size_t done = 0;
    unsigned int slot = 0;
    int ret = 0;
    bool mapped = mapping_mapped(mapping);
    u64 removed = 0;

    *invalidate = false;
    lockdep_assert_held_write(&mapping->invalidate_lock);
    if (!mapped) {
        pgoff_t first = pos >> PAGE_SHIFT;
        unsigned int i, count = DIV_ROUND_UP(offset_in_page(pos) + size, PAGE_SIZE);
        if (mapping->nrpages)
            for (i = 0; i < count; i++)
                removed += dax_invalidate_mapping_entry_sync(mapping, first + i);
        if (READ_ONCE(u->mapping_count))
            idax_untrack_range(u, mapping, first, count);
    }
    if (mapped)
        mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    u->file_stats.stale_indexes += removed;
    while (done < size) {
        u64 logical = offset + done;
        u64 committed_at;
        size_t n = min_t(size_t, size - done, PAGE_SIZE - offset_in_page(logical));
        struct private_page *p;

        ret = update_locked(u, logical, n, buffer + done, lower, context);
        if (ret == -EAGAIN && !done && u->resident && u->resident_count >= u->capacity) {
            idax_upper_unlock(u);
            if (mapped)
                mutex_unlock(&u->mapping_lock);
            up_read(u->fault_gate);
            ret = pressure_writeback(u);
            down_read(u->fault_gate);
            if (mapped)
                mutex_lock(&u->mapping_lock);
            idax_upper_lock(u);
            if (!ret)
                continue;
        }
        if (ret)
            break;
        committed_at = idax_mmap_profile ? ktime_get_ns() : 0;
        p = private_lookup(u, logical >> PAGE_SHIFT);
        cache_page(u, mapping, pos + done, cookie, p);
        /* A reused logical slot may already own this folio while the file
         * alias still maps a punched-hole zero page. Refresh generic writes;
         * valid cached rewrites keep their existing direct-copy path. */
        if (mapped) {
            struct page *next = folio_page(p->folio, 0);
            bool changed;
            if (idax_track_prepared(u, mapping, (pos + done) >> PAGE_SHIFT,
                                  next, logical & PAGE_MASK, cookie, &p->prepared_mapping)) {
                *invalidate = true;
            } else {
                retain_private(u, p);
                ret = dax_idax_transition(mapping, (pos + done) >> PAGE_SHIFT,
                                           next, NULL, &changed);
                if (changed) {
                    get_page(next);
                    pages[slot] = next;
                }
                u->transition.index_converted += !ret;
                u->transition.index_fallback += !!ret;
                if (ret && ret != -ENOENT)
                    *invalidate = true;
            }
        }
        if (mapped)
            u->file_stats.mapped_pages++;
        else
            u->file_stats.unmapped_pages++;
        u->transition.commit_calls++;
        if (idax_mmap_profile)
            idax_mmap_timing(u, 0, ktime_get_ns() - committed_at);
        done += n;
        slot++;
    }
    idax_upper_unlock(u);
    if (mapped)
        mutex_unlock(&u->mapping_lock);
    return done ? done : ret;
}

/* A cached immutable source fixes the physical offset of an existing extent.
 * The inode's shared write lock fixes its layout cookie. A full-page source
 * is staged or copied without faulting. Hole allocation uses the iomap path. */
static ssize_t cached_first_write(struct idax_upper *u, struct address_space *mapping,
                                   loff_t pos, size_t size, const void *buffer, u64 cookie,
                                   struct iov_iter *source)
{
    struct file_chunk *chunk;
    struct page_state *state;
    struct page *page = NULL;
    struct page *expected = NULL;
    pgoff_t index = pos >> PAGE_SHIFT;
    bool changed = true, invalidate = false;
    int converted = -ENODATA;
    u64 committed_at;
    ssize_t ret = 0;

    if (!u->pool_dev || size != PAGE_SIZE || offset_in_page(pos) ||
        !mapping_mapped(mapping))
        return 0;
    filemap_invalidate_lock(mapping);
    down_read(u->fault_gate);
    mutex_lock(&u->mapping_lock);
    /* Only a new page is published. Existing cached folios stay untouched;
     * release/acquire publication keeps concurrent readers on valid data. */
    down_write(&u->lock);
    chunk = lookup_chunk(u, mapping->host, cookie, index >> IDAX_CACHE_SHIFT);
    if (!chunk || !(state = chunk->pages[index & (IDAX_CACHE_PAGES - 1)]) ||
        state->private || !state->shared ||
        u->resident_count >= u->capacity)
        goto unlock;
    expected = virt_to_page(state->shared);
    ret = update_locked_source(u, state->logical, size, buffer, NULL, NULL, source, state);
    if (ret == -EAGAIN) {
        ret = 0; /* The regular path performs pressure writeback and retry. */
        goto unlock;
    }
    if (ret)
        goto unlock;
    ret = size;
    committed_at = idax_mmap_profile ? ktime_get_ns() : 0;
    {
        page = folio_page(state->private->folio, 0);
        if (idax_track_prepared(u, mapping, index, page, state->logical,
                                cookie, &state->private->prepared_mapping)) {
            page = NULL;
            invalidate = true;
        } else {
            retain_private(u, state->private);
            get_page(page);
            converted = dax_idax_transition(mapping, index, page, expected, &changed);
        }
    }
    u->transition.index_converted += !converted;
    u->transition.index_fallback += !!converted;
    u->transition.commit_calls++;
    if (idax_mmap_profile)
        idax_mmap_timing(u, 0, ktime_get_ns() - committed_at);
unlock:
    up_write(&u->lock);
    mutex_unlock(&u->mapping_lock);
    if (ret > 0) {
        if (changed && page && idax_mmap_update(u, mapping, index, 1, &page, &expected))
            invalidate = true;
        if (invalidate) {
            unmap_mapping_range(mapping, pos, PAGE_SIZE, 0);
            invalidate_inode_pages2_range(mapping, index, index);
        }
        if (converted)
            dax_invalidate_mapping_entry_sync(mapping, index);
    }
    if (page)
        put_page(page);
    up_read(u->fault_gate);
    filemap_invalidate_unlock(mapping);
    return ret;
}

static int update_context(struct idax_upper *u, u64 offset, size_t size,
                  const void *buffer, idax_lower_read lower, void *context,
                  bool fault_context)
{
    int ret;
    while ((ret = update_locked(u, offset, size, buffer, lower, context)) == -EAGAIN &&
           u->resident && u->resident_count >= u->capacity) {
        ret = pressure_locked(u, fault_context);
        if (ret)
            break;
    }
    return ret;
}

static int update(struct idax_upper *u, u64 offset, size_t size,
                  const void *buffer, idax_lower_read lower, void *context)
{
    return update_context(u, offset, size, buffer, lower, context, false);
}

int idax_upper_page(struct idax_upper *u, u64 offset, bool write,
                    struct page **page, idax_lower_read lower, void *context)
{
    struct private_page *p;
    int ret;
    idax_upper_lock(u);
    ret = u->error;
    p = private_lookup(u, offset >> PAGE_SHIFT);
    if (!ret && !p && write) {
        /* A zero-length update preserves and writes the entire old page. */
        ret = update_context(u, offset, 0, NULL, lower, context, true);
        p = private_lookup(u, offset >> PAGE_SHIFT);
    }
    if (!ret && !p)
        ret = -ENODATA;
    if (!ret)
        ret = ensure_private(u, p, true);
    if (!ret) {
        /* This reference protects the selected folio until track either
         * commits its retention or fails before a PTE can be installed. */
        if (write) {
            p->mapped_writable = true;
            if (u->resident)
                dirty_page(u, p);
        }
        *page = folio_page(p->folio, 0);
        get_page(*page);
    }
    idax_upper_unlock(u);
    return ret;
}

int idax_upper_read(struct idax_upper *u, u64 offset, void *buffer, size_t size)
{
    struct private_page *p;
    int ret;
    idax_upper_lock(u);
    p = private_lookup(u, offset >> PAGE_SHIFT);
    ret = u->error ?: (p ? 0 : -ENODATA);
    if (!ret)
        ret = ensure_private(u, p, false);
    if (!ret) {
        memcpy(buffer, folio_address(p->folio) + offset_in_page(offset), size);
        account_read(u, size);
    }
    idax_upper_unlock(u);
    return ret;
}

ssize_t idax_upper_rw(struct idax_upper *u, u64 offset, size_t size,
                     struct iov_iter *iter, idax_lower_read lower, void *context,
                     size_t *shared_length, struct address_space *mapping,
                     loff_t file_pos, u64 cookie)
{
    struct private_page *p;
    void *buffer;
    size_t copied;
    int ret;

    /* User faults can acquire mmap/invalidate locks. Never copy user memory
     * with u->lock held: truncate takes invalidate_lock before u->lock. */
    if (iov_iter_rw(iter) == WRITE) {
        /* fs/dax already staged user input before taking invalidate_lock.
         * A contiguous KVEC is kernel memory: consume it directly instead
         * of allocating and copying a second staging buffer. Other iterator
         * types, including BVEC, retain the fault-safe staging path. */
        if (iov_iter_is_kvec(iter) && size <= iov_iter_single_seg_count(iter)) {
            buffer = iter->kvec->iov_base + iter->iov_offset;
            idax_upper_lock(u);
            ret = update(u, offset, size, buffer, lower, context);
            if (!ret)
                cache_page(u, mapping, file_pos, cookie,
                           private_lookup(u, offset >> PAGE_SHIFT));
            idax_upper_unlock(u);
            if (!ret)
                iov_iter_advance(iter, size);
            return ret ? ret : size;
        }
        buffer = kmalloc(size, GFP_NOIO);
        if (!buffer)
            return -ENOMEM;
        copied = copy_from_iter(buffer, size, iter);
        if (!copied) {
            kfree(buffer);
            return -EFAULT;
        }
        idax_upper_lock(u);
        ret = update(u, offset, copied, buffer, lower, context);
        if (!ret)
            cache_page(u, mapping, file_pos, cookie,
                       private_lookup(u, offset >> PAGE_SHIFT));
        idax_upper_unlock(u);
        kfree(buffer);
        if (ret)
            iov_iter_revert(iter, copied);
        return ret ? ret : copied;
    }

    idax_upper_lock(u);
    p = private_lookup(u, offset >> PAGE_SHIFT);
    ret = u->error ?: (p ? 0 : -ENODATA);
    if (ret == -ENODATA && shared_length &&
        *shared_length > PAGE_SIZE - offset_in_page(offset)) {
        unsigned long next = (offset >> PAGE_SHIFT) + 1;
        while ((p = xa_find(&u->pages, &next, ULONG_MAX, XA_PRESENT))) {
            if (!p->prepared) {
                *shared_length = min_t(u64, *shared_length,
                                       ((u64)next << PAGE_SHIFT) - offset);
                break;
            }
            next++;
        }
    }
    if (ret) {
        idax_upper_unlock(u);
        return ret;
    }
    ret = ensure_private(u, p, false);
    if (ret) {
        idax_upper_unlock(u);
        return ret;
    }
    cache_page(u, mapping, file_pos, cookie, p);
    buffer = kmalloc(size, GFP_NOIO);
    if (!buffer) {
        idax_upper_unlock(u);
        return -ENOMEM;
    }
    memcpy(buffer, folio_address(p->folio) + offset_in_page(offset), size);
    idax_upper_unlock(u);
    copied = copy_to_iter(buffer, size, iter);
    kfree(buffer);
    account_read(u, copied);
    return copied;
}

int idax_upper_write(struct idax_upper *u, u64 offset, const void *buffer,
                     size_t size, idax_lower_read lower, void *context)
{
    int ret;
    idax_upper_lock(u);
    ret = update(u, offset, size, buffer, lower, context);
    idax_upper_unlock(u);
    return ret;
}

int idax_upper_zero(struct idax_upper *u, u64 offset, size_t size,
                    idax_lower_read lower, void *context)
{
    return idax_upper_write(u, offset, NULL, size, lower, context);
}

void idax_upper_status(struct idax_upper *u, struct idax_page_status *s)
{
    struct idax_access_counters counters;
    struct private_page *p;
    idax_upper_lock(u);
    p = private_lookup(u, s->logical >> PAGE_SHIFT);
    s->state = p ? 1 : 0;
    s->upper_offset = p ? p->offset : U64_MAX;
    s->private_pages = u->count;
    s->capacity_pages = u->capacity;
    s->cow_bytes = u->cow_bytes;
    s->write_bytes = u->write_bytes;
    idax_upper_access_counters(u, &counters);
    s->read_bytes = counters.read_bytes;
    s->flushes = u->flushes;
    s->error = u->error;
    idax_upper_unlock(u);
}

void idax_upper_cache_stats(struct idax_upper *u, struct idax_cache_stats *s)
{
    struct private_page *p;
    unsigned long index;
    u32 id = s->id;
    *s = (struct idax_cache_stats) { .id = id };
    mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    s->resident_pages = u->resident_count;
    s->resident_limit = u->capacity;
    s->peak_resident_pages = u->resident_peak;
    s->changed_pages = u->count;
    for_each_dirty(u, index, p)
        s->dirty_pages++;
    list_for_each_entry(p, &u->resident_pages, resident_node)
        if (p->mmap_retained)
            s->mmap_retained_pages++;
    s->evictions = u->evictions;
    s->reloads = u->reloads;
    s->pressure_write_pages = u->pressure_write_pages;
    s->file_entries = u->cache_files;
    s->file_chunks = u->cache_file_chunks;
    s->state_chunks = u->cache_state_chunks;
    s->cache_metadata_bytes = (u64)u->cache_files * sizeof(struct idax_file_cache) +
        (u64)u->cache_file_chunks * sizeof(struct file_chunk) +
        (u64)u->cache_state_chunks * sizeof(struct state_chunk) +
        idax_mapping_metadata_bytes(u);
    s->private_metadata_bytes = (u->count + u->prepared_count) * sizeof(struct private_page);
    idax_upper_unlock(u);
    mutex_unlock(&u->mapping_lock);
}

void idax_upper_writeback_stats(struct idax_upper *u, struct idax_writeback_stats *s)
{
    struct private_page *p;
    unsigned long index, oldest = jiffies;
    u32 id = s->id;
    idax_upper_lock(u);
    *s = u->wb;
    s->id = id;
    s->dirty_pages = atomic64_read(&u->dirty_count);
    for_each_dirty(u, index, p)
        if (time_before(p->dirty_since, oldest))
            oldest = p->dirty_since;
    s->oldest_dirty_ms = jiffies_to_msecs(jiffies - oldest);
    s->completed_sequence = u->write_bytes >> PAGE_SHIFT;
    s->durable_sequence = u->durable_bytes >> PAGE_SHIFT;
    s->flushes = u->flushes;
    idax_upper_unlock(u);
}
