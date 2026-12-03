/* Read-only kernel mappings carry no FS_DAX page descriptors. The bounded
 * cache belongs to a binding; each active reader independently pins it. */
#define NATIVE_READ_WINDOWS 4096
static bool short_read;
module_param(short_read, bool, 0444);
static bool tail_read;
module_param(tail_read, bool, 0444);
static bool tail_small_files;
module_param(tail_small_files, bool, 0444);
static bool tail_read_only;
module_param(tail_read_only, bool, 0444);
static bool tail_exec_fallback;
module_param(tail_exec_fallback, bool, 0444);
enum { TR_ATTEMPTS, TR_FILLED, TR_BYTES, TR_STALE, TR_EXISTING, TR_FALLBACK, TR_COUNT };
static atomic64_t tail_read_stats[TR_COUNT];
enum { SR_CALLS, SR_BYTES, SR_HITS, SR_MAPS, SR_UNMAPS, SR_WINDOWS, SR_VIRTUAL,
       SR_PREPARE_CALLS, SR_PREPARE_BYTES, SR_COUNT };
static atomic64_t short_read_stats[SR_COUNT];

struct native_read_window {
    void __iomem *address;
    unsigned long index;
    refcount_t users;
    struct list_head lru;
    struct rcu_head rcu;
    unsigned long epoch;
    DECLARE_BITMAP(prepared, SZ_2M / PAGE_SIZE);
};

struct native_read_cache {
    struct mutex lock;
    struct xarray windows;
    struct list_head lru;
    unsigned int count;
};

static void read_window_destroy(struct native_read_window *w)
{
    WARN_ON(refcount_read(&w->users));
    iounmap(w->address);
    atomic64_inc(&short_read_stats[SR_UNMAPS]);
    atomic64_dec(&short_read_stats[SR_WINDOWS]);
    atomic64_sub(SZ_2M, &short_read_stats[SR_VIRTUAL]);
    atomic64_sub(ksize(w), &source_bytes);
    kfree_rcu(w, rcu);
}

static void read_cache_destroy(struct native_read_cache *c)
{
    struct native_read_window *w;
    unsigned long index;
    if (!c) return;
    xa_for_each(&c->windows, index, w) {
        WARN_ON(!refcount_dec_and_test(&w->users));
        read_window_destroy(w);
    }
    xa_destroy(&c->windows);
    atomic64_sub(ksize(c), &source_bytes);
    kfree(c);
}

static struct native_read_cache *read_cache_get(struct native_binding *b)
{
    struct native_read_cache *c = smp_load_acquire(&b->read_cache), *existing;
    if (c) return c;
    c = kzalloc(sizeof(*c), GFP_NOFS);
    if (!c) return NULL;
    mutex_init(&c->lock);
    xa_init(&c->windows);
    INIT_LIST_HEAD(&c->lru);
    /* The caller owns a binding reference. Publish once without taking the
     * device ioctl lock, whose user copies may fault into this mapping. */
    existing = cmpxchg_release(&b->read_cache, NULL, c);
    if (existing) {
        kfree(c);
        return smp_load_acquire(&b->read_cache);
    }
    atomic64_add(ksize(c), &source_bytes);
    return c;
}

static struct native_read_window *read_window_get(struct native_binding *b, u64 offset,
                                                  size_t length, bool *prepare)
{
    struct native_read_cache *c = read_cache_get(b);
    struct native_read_window *w, *retired = NULL;
    unsigned long index = offset / SZ_2M;
    unsigned int noio;
    int ret;
    *prepare = false;
    if (!c) return ERR_PTR(-ENOMEM);
    rcu_read_lock();
    w = xa_load(&c->windows, index);
    if (w && refcount_inc_not_zero(&w->users)) {
        rcu_read_unlock();
        atomic64_inc(&short_read_stats[SR_HITS]);
        if (length <= PAGE_SIZE ||
            (READ_ONCE(w->epoch) == READ_ONCE(source_policy_epoch) &&
             find_next_zero_bit(w->prepared,
                DIV_ROUND_UP((offset & (SZ_2M - 1)) + length, PAGE_SIZE),
                (offset & (SZ_2M - 1)) >> PAGE_SHIFT) >=
                DIV_ROUND_UP((offset & (SZ_2M - 1)) + length, PAGE_SIZE))) return w;
        mutex_lock(&c->lock);
        goto out;
    }
    rcu_read_unlock();
    mutex_lock(&c->lock);
    w = xa_load(&c->windows, index);
    if (w) {
        refcount_inc(&w->users);
        atomic64_inc(&short_read_stats[SR_HITS]);
        goto out;
    }
    if (c->count == NATIVE_READ_WINDOWS) {
        list_for_each_entry(w, &c->lru, lru) {
            if (refcount_dec_if_one(&w->users)) { retired = w; break; }
        }
        if (!retired) { w = ERR_PTR(-EAGAIN); goto out; }
        xa_erase(&c->windows, retired->index);
        list_del(&retired->lru);
        c->count--;
    }
    noio = memalloc_noio_save();
    w = kzalloc(sizeof(*w), GFP_KERNEL);
    if (!w) { w = ERR_PTR(-ENOMEM); goto restore; }
    w->address = ioremap_cache(b->dev->physical + index * (u64)SZ_2M, SZ_2M);
    if (!w->address) { kfree(w); w = ERR_PTR(-ENOMEM); goto restore; }
    w->index = index;
    w->epoch = READ_ONCE(source_policy_epoch);
    refcount_set(&w->users, 2); /* cache ownership and this read */
    ret = xa_err(xa_store(&c->windows, index, w, GFP_KERNEL));
    if (ret) { iounmap(w->address); kfree(w); w = ERR_PTR(ret); goto restore; }
    list_add_tail(&w->lru, &c->lru);
    c->count++;
    atomic64_add(ksize(w), &source_bytes);
    atomic64_inc(&short_read_stats[SR_MAPS]);
    atomic64_inc(&short_read_stats[SR_WINDOWS]);
    atomic64_add(SZ_2M, &short_read_stats[SR_VIRTUAL]);
restore:
    memalloc_noio_restore(noio);
out:
    if (!IS_ERR(w) && length > PAGE_SIZE) {
        unsigned int first = (offset & (SZ_2M - 1)) >> PAGE_SHIFT;
        unsigned int last = DIV_ROUND_UP((offset & (SZ_2M - 1)) + length, PAGE_SIZE);
        if (w->epoch != READ_ONCE(source_policy_epoch)) {
            bitmap_zero(w->prepared, SZ_2M / PAGE_SIZE);
            WRITE_ONCE(w->epoch, READ_ONCE(source_policy_epoch));
        }
        if (find_next_zero_bit(w->prepared, last, first) < last) {
            bitmap_set(w->prepared, first, last - first);
            *prepare = true;
        }
    }
    mutex_unlock(&c->lock);
    if (retired) read_window_destroy(retired);
    return w;
}

static void read_window_put(struct native_binding *b, struct native_read_window *w)
{
    WARN_ON(refcount_dec_and_test(&w->users));
}
