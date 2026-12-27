/* Mount-scoped immutable catalog. Entries own source references, never inodes.
 * Filesystem freeze serializes publication. Runtime lock order is invalidate
 * lock -> catalog lock -> i_pages. Dirty ranges survive writeback and reclaim. */
struct catalog_extent {
    struct native_binding *binding;
    u64 logical, offset, length;
};
/* Optional refinement of the conservative byte envelope. Allocate a map
 * only for a disjoint write in one aligned 16 MiB region (4 KiB pages).
 * A set bit forbids using the old page, including for a partial write. */
#define CATALOG_MAP_PAGES 4096UL
struct catalog_page_map {
    u64 version;
    DECLARE_BITMAP(bits, CATALOG_MAP_PAGES);
};
struct catalog_dirty_range {
    u64 first, last;
    struct catalog_page_map *map;
};
static bool dirty_gaps;
module_param(dirty_gaps, bool, 0644);
static atomic64_t gap_maps, gap_fallbacks, gap_activations, gap_pages;

static int gap_counts_get(char *buf, const struct kernel_param *kp)
{
    return sysfs_emit(buf, "%lld %lld %lld %lld\n", atomic64_read(&gap_maps),
                      atomic64_read(&gap_fallbacks), atomic64_read(&gap_activations),
                      atomic64_read(&gap_pages));
}

static const struct kernel_param_ops gap_counts_ops = { .get = gap_counts_get };
module_param_cb(gap_counts, &gap_counts_ops, NULL, 0444);
struct catalog_inode {
    u64 generation;
    u64 resolved_epoch, resolved_first, resolved_last;
    struct address_space *mapping;
    union {
        struct catalog_dirty_range *changes;
        struct native_source **seeds;
    } state;
    unsigned int count;
    bool dirty, accessed, seeded;
    struct catalog_extent extents[];
};
struct handoff_batch {
    struct rb_root files;
    struct handoff_file *recent;
    u64 epoch, bytes, completed, before_freeze;
};
struct native_catalog {
    spinlock_t journal_lock;
    struct handoff_batch journal, sealed;
    struct page *discard_guard;
    unsigned int discard_guard_index;
    struct mutex lock;
    struct xarray inodes, bindings;
    struct idax_device *dev;
    u64 epoch, bytes, installs, installed_pages, dirty_events;
    u64 resident_members, live_members, range_transitions, range_batches;
    struct native_block_root *block, *pending_block;
    u64 block_lookups, block_nodes, block_resolves, block_switches, block_pruned;
    unsigned long block_prune_cursor;
};
#include "native_handoff.inc"

static void block_root_free(struct native_block_root *);
static int block_resolve(struct address_space *, pgoff_t, pgoff_t);

/* Existing xarray marks index the two dynamic subsets without per-entry
 * allocation. The catalog lock serializes flags, marks and publication. */
#define CATALOG_DIRTY XA_MARK_0
#define CATALOG_ACCESSED XA_MARK_1
#define CATALOG_RESIDENT XA_MARK_2
#define CATALOG_DIRTY_PREFIX BIT_ULL(63)
#define CATALOG_PRESENT_PREFIX BIT_ULL(62)
#define CATALOG_CACHE_EPOCH GENMASK_ULL(61, 32)
#define CATALOG_ABSENT (CATALOG_DIRTY_PREFIX | CATALOG_PRESENT_PREFIX)
static struct lock_class_key catalog_inodes_key;

static bool catalog_absent(struct native_catalog *c, struct address_space *mapping)
{
    u64 epoch = READ_ONCE(c->epoch);
    return epoch < (1ULL << 30) && READ_ONCE(mapping->idax_catalog_epoch) ==
        (CATALOG_ABSENT | epoch << 32);
}

static void catalog_remember_absent(struct native_catalog *c, struct address_space *mapping)
{
    u64 epoch = READ_ONCE(c->epoch);
    if (epoch < (1ULL << 30))
        WRITE_ONCE(mapping->idax_catalog_epoch, CATALOG_ABSENT | epoch << 32);
}

static void catalog_dirty_mark(struct native_catalog *c, unsigned long ino,
                               bool dirty)
{
    xa_lock_irq(&c->inodes);
    if (dirty) __xa_set_mark(&c->inodes, ino, CATALOG_DIRTY);
    else __xa_clear_mark(&c->inodes, ino, CATALOG_DIRTY);
    xa_unlock_irq(&c->inodes);
}

/* Membership changes only at zero/nonzero transitions. No inode reference is
 * retained: the last cache removal clears mapping before inode reclamation.
 * i_pages -> inodes.xa_lock is independent of the sleeping catalog lock. */
void idax_catalog_residency(struct address_space *mapping)
{
    struct inode *inode = mapping->host;
    struct native_catalog *c = READ_ONCE(inode->i_sb->s_idax_catalog);
    struct catalog_inode *ci;
    bool resident = mapping->nrpages != 0;
    bool live = resident || mapping->nr_shared;
    unsigned long flags;

    if (!c || !S_ISREG(inode->i_mode)) return;
    lockdep_assert_held(&mapping->i_pages.xa_lock);
    if (catalog_absent(c, mapping)) return;
    xa_lock_irqsave(&c->inodes, flags);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (!ci || xa_is_zero(ci) || ci->generation != inode->i_generation) {
        catalog_remember_absent(c, mapping);
        goto out;
    }
    if (xa_get_mark(&c->inodes, inode->i_ino, CATALOG_RESIDENT) != resident) {
        if (resident) { __xa_set_mark(&c->inodes, inode->i_ino, CATALOG_RESIDENT); c->resident_members++; }
        else { __xa_clear_mark(&c->inodes, inode->i_ino, CATALOG_RESIDENT); c->resident_members--; }
        c->range_transitions++;
    }
    if (ci->accessed != live) {
        if (live) { __xa_set_mark(&c->inodes, inode->i_ino, CATALOG_ACCESSED); c->live_members++; }
        else { __xa_clear_mark(&c->inodes, inode->i_ino, CATALOG_ACCESSED); c->live_members--; }
        ci->accessed = live;
        c->range_transitions++;
    }
    WRITE_ONCE(ci->mapping, live ? mapping : NULL);
out:
    xa_unlock_irqrestore(&c->inodes, flags);
}

static void catalog_accessed(struct native_catalog *c, struct catalog_inode *ci,
                             struct address_space *mapping)
{
    lockdep_assert_held(&c->lock);
    if (READ_ONCE(ci->mapping) == mapping ||
        (!READ_ONCE(mapping->nrpages) && !READ_ONCE(mapping->nr_shared))) return;
    xa_lock_irq(&mapping->i_pages);
    idax_catalog_residency(mapping);
    xa_unlock_irq(&mapping->i_pages);
}

static u64 catalog_change_bytes(struct catalog_dirty_range *range)
{
    return range ? sizeof(*range) + (range->map ? sizeof(*range->map) : 0) : 0;
}

static void catalog_change_free(struct catalog_dirty_range *range)
{
    if (range) kfree(range->map);
    kfree(range);
}

static u64 catalog_inode_bytes(struct catalog_inode *ci)
{
    return struct_size(ci, extents, ci->count) +
        (ci->seeded ? ci->count * sizeof(*ci->state.seeds) :
         catalog_change_bytes(ci->state.changes));
}

static void catalog_drop_map(struct native_catalog *c, struct catalog_dirty_range *r)
{
    if (!r->map) return;
    kfree(r->map);
    r->map = NULL;
    c->bytes -= sizeof(*r->map);
    atomic64_inc(&gap_fallbacks);
}

static void catalog_extend_dirty(struct native_catalog *c, struct catalog_dirty_range *r,
                                 u64 start, u64 end)
{
    u64 lo = min(r->first, start), hi = max(r->last, end);
    pgoff_t base = round_down(lo >> PAGE_SHIFT, CATALOG_MAP_PAGES);
    pgoff_t first = start >> PAGE_SHIFT, last = (end - 1) >> PAGE_SHIFT;
    pgoff_t old_first = r->first >> PAGE_SHIFT, old_last = (r->last - 1) >> PAGE_SHIFT;

    if (!READ_ONCE(dirty_gaps) || !c->block ||
        ((hi - 1) >> PAGE_SHIFT) - base >= CATALOG_MAP_PAGES) {
        /* The complete envelope is always authoritative on fallback. */
        catalog_drop_map(c, r);
    } else if (!r->map && (old_last + 1 < first || last + 1 < old_first)) {
        r->map = kzalloc(sizeof(*r->map), GFP_NOFS);
        if (r->map) {
            /* A previous allocation could have failed. Never infer clean
             * pages inside any earlier untracked envelope. */
            bitmap_set(r->map->bits, old_first - base, old_last - old_first + 1);
            c->bytes += sizeof(*r->map);
            atomic64_inc(&gap_maps);
        } else atomic64_inc(&gap_fallbacks);
    }
    if (r->map) {
        bitmap_set(r->map->bits, first - base, last - first + 1);
        r->map->version = c->dirty_events + 1;
    }
    r->first = lo;
    r->last = hi;
}

static struct catalog_page_map *catalog_map(struct catalog_inode *ci)
{
    return ci->dirty && ci->state.changes ? ci->state.changes->map : NULL;
}

static u64 catalog_map_version(struct catalog_inode *ci)
{
    struct catalog_page_map *map = catalog_map(ci);
    return map && READ_ONCE(dirty_gaps) ? map->version : 0;
}

static u64 catalog_dirty_first(struct catalog_inode *ci)
{
    return ci->dirty && ci->state.changes ? ci->state.changes->first : 0;
}

static u64 catalog_dirty_last(struct catalog_inode *ci)
{
    return ci->dirty ? (ci->state.changes ? ci->state.changes->last : LLONG_MAX) : 0;
}

static void catalog_inode_free(struct catalog_inode *ci)
{
    unsigned int n;
    if (!ci) return;
    if (ci->seeded) {
        for (n = 0; n < ci->count; n++) source_put(ci->state.seeds[n]);
        kvfree(ci->state.seeds);
    } else {
        for (n = 0; n < ci->count; n++) {
            struct catalog_extent *e = &ci->extents[n];
            binding_density_update(e->binding, e->offset, e->length, -1);
            native_binding_put_catalog(e->binding);
        }
        catalog_change_free(ci->state.changes);
    }
    kvfree(ci);
}

void idax_catalog_destroy(struct super_block *sb)
{
    struct native_catalog *c = sb->s_idax_catalog;
    struct catalog_inode *ci;
    unsigned long ino;
    if (!c) return;
    sb->s_idax_catalog = NULL;
    discard_guard_release(c);
    handoff_retire(&c->journal);
    handoff_retire(&c->sealed);
    xa_for_each(&c->inodes, ino, ci) catalog_inode_free(ci);
    xa_destroy(&c->inodes);
    mutex_lock(&c->dev->lock);
    {
        struct native_binding *binding;
        xa_for_each(&c->bindings, ino, binding) binding->registry = NULL;
    }
    mutex_unlock(&c->dev->lock);
    xa_destroy(&c->bindings);
    block_root_free(c->block);
    block_root_free(c->pending_block);
    kfree(c);
}

void idax_catalog_forget(struct inode *inode)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct catalog_inode *ci;
    if (!c) return;
    handoff_invalidate(inode);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (ci && ci->generation == inode->i_generation) {
        if (c->block && !ci->dirty && !ci->mapping) {
            xa_erase_irq(&c->inodes, inode->i_ino);
            c->bytes -= catalog_inode_bytes(ci);
            catalog_inode_free(ci);
            goto out;
        }
        if (!ci->dirty) catalog_dirty_mark(c, inode->i_ino, true);
        ci->dirty = true;
        if (ci->state.changes) {
            catalog_drop_map(c, ci->state.changes);
            ci->state.changes->first = 0;
            ci->state.changes->last = LLONG_MAX;
        }
    }
out:
    mutex_unlock(&c->lock);
}

int idax_catalog_dirty(struct inode *inode, loff_t start, loff_t end)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct address_space *mapping = inode->i_mapping;
    struct catalog_inode *ci;
    u64 cached, epoch, prefix;
    int ret = 0;
    if (!c || !S_ISREG(inode->i_mode) || end <= start) return 0;
    if (!start && end == LLONG_MAX) handoff_invalidate(inode);
    else if (READ_ONCE(handoff_mode) == HANDOFF_INDEXED && READ_ONCE(c->block) &&
             !mapping_idax_native(mapping) && !mapping_max_folio_order(mapping) &&
             mapping_empty(mapping)) {
        /* An empty mapping has no workingset shadows. Select native values
         * before the first insertion, never sweep i_pages at checkpoint. */
        xa_lock_irq(&mapping->i_pages);
        if (mapping_empty(mapping))
            set_bit(AS_IDAX_NATIVE, &mapping->flags);
        xa_unlock_irq(&mapping->i_pages);
    }
    cached = READ_ONCE(mapping->idax_catalog_epoch);
    epoch = READ_ONCE(c->epoch);
    if ((cached & CATALOG_DIRTY_PREFIX) &&
        ((cached & CATALOG_CACHE_EPOCH) >> 32) == epoch &&
        end <= (cached & U32_MAX) << PAGE_SHIFT) return 0;
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (!ci || ci->generation != inode->i_generation) {
        struct catalog_inode *fresh = kzalloc(sizeof(*fresh), GFP_NOFS);
        if (!fresh) { ret = -ENOMEM; goto out; }
        fresh->generation = inode->i_generation;
        ret = xa_err(xa_store_irq(&c->inodes, inode->i_ino, fresh, GFP_NOFS));
        if (ret) { kfree(fresh); goto out; }
        if (ci) c->bytes -= catalog_inode_bytes(ci);
        catalog_inode_free(ci);
        c->bytes += sizeof(*fresh);
        ci = fresh;
        /* A first write creates the record in this epoch. Its existing
         * ordinary folios must join the resident set immediately. */
        WRITE_ONCE(mapping->idax_catalog_epoch, 0);
    }
    if (!ci->dirty) {
        ci->state.changes = kmalloc(sizeof(*ci->state.changes), GFP_NOFS);
        if (ci->state.changes) {
            *ci->state.changes = (struct catalog_dirty_range){start, end};
            c->bytes += sizeof(*ci->state.changes);
        }
        /* Allocation failure conservatively marks the whole file dirty. */
        catalog_dirty_mark(c, inode->i_ino, true);
    }
    else if (ci->state.changes) {
        catalog_extend_dirty(c, ci->state.changes, start, end);
    }
    ci->dirty = true;
    catalog_accessed(c, ci, inode->i_mapping);
    c->dirty_events++;
    /* Cache an already recorded full-page prefix in the existing epoch word.
     * A new root or a page removal invalidates it. Hits need no catalog lock
     * and cannot extend the authoritative dirty interval. */
    prefix = catalog_dirty_last(ci) >> PAGE_SHIFT;
    if (catalog_map(ci))
        prefix = min_t(u64, prefix, find_first_zero_bit(catalog_map(ci)->bits, CATALOG_MAP_PAGES));
    cached = !catalog_dirty_first(ci) && prefix && c->epoch < (1ULL << 30) ?
        CATALOG_DIRTY_PREFIX | c->epoch << 32 | min_t(u64, prefix, U32_MAX) : 0;
    WRITE_ONCE(mapping->idax_catalog_epoch, cached);
out:
    mutex_unlock(&c->lock);
    return ret;
}

/* Install only the requested logical window. Registration runs before inode,
 * mapping and catalog locks; the immutable plan is revalidated at publication. */
static bool catalog_range_present(struct address_space *mapping, pgoff_t first,
                                  pgoff_t last)
{
    struct native_catalog *c = READ_ONCE(mapping->host->i_sb->s_idax_catalog);
    u64 cached = READ_ONCE(mapping->idax_catalog_epoch);
    u64 epoch = c ? READ_ONCE(c->epoch) : 0;
    pgoff_t begin = first, prefix = 0;
    bool present = true;

    /* A verified resident prefix remains valid until a page removal. The
     * same i_pages lock serializes publication and invalidation of this hint.
     * Reads still acquire and recheck each actual entry before using bytes. */
    if ((cached & CATALOG_PRESENT_PREFIX) &&
        ((cached & CATALOG_CACHE_EPOCH) >> 32) == epoch &&
        last <= (cached & U32_MAX)) return true;
    xa_lock_irq(&mapping->i_pages);
    cached = READ_ONCE(mapping->idax_catalog_epoch);
    if ((cached & CATALOG_PRESENT_PREFIX) &&
        ((cached & CATALOG_CACHE_EPOCH) >> 32) == epoch)
        prefix = cached & U32_MAX;
    while (first < last) {
        void *value = xa_load(&mapping->i_pages, first);
        if (!value) { present = false; break; }
        if (xa_is_value(value)) {
            struct native_entry *e;
            if (!mapping_idax_native(mapping)) { present = false; break; }
            e = value_entry(value);
            first = e->index + (1UL << e->order);
        } else first = folio_next_index(page_folio((struct page *)value));
    }
    if (present && c && begin <= prefix && last <= U32_MAX && epoch < (1ULL << 30))
        WRITE_ONCE(mapping->idax_catalog_epoch,
            CATALOG_PRESENT_PREFIX | epoch << 32 | max(prefix, last));
    xa_unlock_irq(&mapping->i_pages);
    return present;
}

static void catalog_mark_native(struct address_space *mapping)
{
    struct inode *inode = mapping->host;
    if (!mapping_idax_native(mapping)) {
        XA_STATE(xas, &mapping->i_pages, 0);
        void *value;
        xas_set_update(&xas, workingset_update_node);
        spin_lock(&inode->i_lock);
        xas_lock_irq(&xas);
        xas_for_each(&xas, value, ULONG_MAX)
            if (xa_is_value(value)) xas_store(&xas, NULL);
        set_bit(AS_IDAX_NATIVE, &mapping->flags);
        xas_unlock_irq(&xas);
        spin_unlock(&inode->i_lock);
        mapping_set_folio_order_range(mapping, 0, 0);
    }
}

#include "native_tail.inc"

static int catalog_activate_range(struct address_space *mapping, pgoff_t first,
                                  pgoff_t last, pgoff_t requested_last)
{
    struct inode *inode = mapping->host;
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct catalog_inode *ci;
    struct native_source **plans = NULL;
    u64 epoch, sequence, dirty_first = 0, dirty_last = 0, installed = 0, map_version;
    unsigned int n, count = 0, nofs, retries = 0;
    bool dirty = false;
    int ret = 0;
    if (!c) return 0;
    ret = block_resolve(mapping, first, requested_last > last ? requested_last : last);
    if (ret) return ret;
    if (mapping_idax_native(mapping) && catalog_absent(c, mapping)) return 0;
    last = min_t(pgoff_t, last, i_size_read(inode) >> PAGE_SHIFT);
    if (mapping_idax_native(mapping) && (first >= last ||
        catalog_range_present(mapping, first, last)))
        return catalog_fill_tail(mapping, first, requested_last);
retry:
    nofs = memalloc_nofs_save();
    filemap_invalidate_lock(mapping);
    catalog_mark_native(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (!ci || ci->generation != inode->i_generation) {
        catalog_remember_absent(c, mapping);
        goto unlock;
    }
    if (first >= last) goto unlock;
    catalog_accessed(c, ci, mapping);
    epoch = c->epoch;
    dirty = ci->dirty; dirty_first = catalog_dirty_first(ci); dirty_last = catalog_dirty_last(ci);
    map_version = catalog_map_version(ci);
    xa_lock_irq(&mapping->i_pages);
    sequence = mapping->idax_catalog_seq;
    xa_unlock_irq(&mapping->i_pages);
    plans = kvcalloc(ci->count, sizeof(*plans), GFP_NOFS);
    if (ci->count && !plans) { ret = -ENOMEM; goto unlock; }
    for (n = 0; n < ci->count; n++) {
        struct catalog_extent *s = &ci->extents[n];
        struct native_source *p;
        u64 begin = max_t(u64, (u64)first << PAGE_SHIFT, s->logical);
        u64 end = min_t(u64, (u64)last << PAGE_SHIFT, s->logical + s->length);
        if (begin >= end) continue;
        if (dirty && begin >= dirty_first && end <= dirty_last) {
            pgoff_t base = round_down(dirty_first >> PAGE_SHIFT, CATALOG_MAP_PAGES);
            pgoff_t limit = (end >> PAGE_SHIFT) - base;
            if (!map_version || find_next_zero_bit(catalog_map(ci)->bits, limit,
                    (begin >> PAGE_SHIFT) - base) == limit) continue;
        }
        if (catalog_range_present(mapping, begin >> PAGE_SHIFT, end >> PAGE_SHIFT)) continue;
        p = kzalloc(sizeof(*p), GFP_NOFS);
        if (!p) { ret = -ENOMEM; break; }
        p->dev = s->binding->dev; p->binding = s->binding;
        refcount_inc(&p->binding->refs);
        p->extent = (struct idax_extent){ .logical = begin,
            .offset = s->offset + begin - s->logical, .length = end - begin,
            .binding = s->binding->extent.binding,
            .generation = s->binding->extent.generation };
        p->predict_start = s->offset;
        p->predict_end = s->logical + s->length;
        /* Preserve established large-file boundary policy. Newly shared
         * small files carry bounds so one short extent cannot promote the
         * unrelated contents of its surrounding source subsection. */
        p->wide_policy = i_size_read(inode) >= (512 << 10);
        refcount_set(&p->refs, 1);
        INIT_DELAYED_WORK(&p->release, native_source_release);
        atomic64_add(ksize(p), &source_bytes);
        plans[count++] = p;
    }
    mutex_unlock(&c->lock);
    filemap_invalidate_unlock(mapping);
    memalloc_nofs_restore(nofs);
    if (ret) goto release;
    for (n = 0; n < count; n++) {
        struct native_source *p = plans[n];
        ret = source_get_pages(p);
        if (ret) goto release;
    }
    nofs = memalloc_nofs_save();
    filemap_invalidate_lock(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    xa_lock_irq(&mapping->i_pages);
    if (c->epoch != epoch || sequence != mapping->idax_catalog_seq || !ci ||
        ci->generation != inode->i_generation || ci->dirty != dirty ||
        catalog_map_version(ci) != map_version ||
        catalog_dirty_first(ci) != dirty_first || catalog_dirty_last(ci) != dirty_last) ret = -EAGAIN;
    xa_unlock_irq(&mapping->i_pages);
    if (ret) goto unlock;
    for (n = 0; n < count; n++) {
        struct native_source *s = plans[n];
        pgoff_t pos = s->extent.logical >> PAGE_SHIFT;
        pgoff_t limit = min_t(u64, (s->extent.logical + s->extent.length) >> PAGE_SHIFT,
                             i_size_read(inode) >> PAGE_SHIFT);
        while (pos < limit) {
            unsigned long next = pos;
            pgoff_t stop = limit;
            u64 prior = installed;
            void *value;
            if (map_version) {
                unsigned long *bits = catalog_map(ci)->bits;
                pgoff_t base = round_down(dirty_first >> PAGE_SHIFT, CATALOG_MAP_PAGES);
                if (pos < base) stop = min(stop, base);
                else if (pos - base < CATALOG_MAP_PAGES) {
                    pgoff_t clean = base + find_next_zero_bit(bits, CATALOG_MAP_PAGES, pos - base);
                    if (pos < clean) { pos = min(limit, clean); continue; }
                    stop = min(stop, base + find_next_bit(bits, CATALOG_MAP_PAGES, pos - base));
                }
            } else if (ci->dirty) {
                pgoff_t begin = catalog_dirty_first(ci) >> PAGE_SHIFT;
                u64 last_dirty = catalog_dirty_last(ci);
                pgoff_t end = last_dirty == LLONG_MAX ? ULONG_MAX : DIV_ROUND_UP(last_dirty, PAGE_SIZE);
                if (pos >= begin && pos < end) { pos = min(limit, end); continue; }
                if (pos < begin) stop = min(stop, begin);
            }
            xa_lock_irq(&mapping->i_pages);
            value = xa_find(&mapping->i_pages, &next, stop - 1, XA_PRESENT);
            if (value && next == pos) {
                pos = xa_is_value(value) ? value_entry(value)->index + (1UL << value_entry(value)->order) :
                    folio_next_index(page_folio((struct page *)value));
                xa_unlock_irq(&mapping->i_pages);
                continue;
            }
            xa_unlock_irq(&mapping->i_pages);
            if (value) stop = next;
            ret = entry_install_run(mapping, s, pos, stop - pos, &installed);
            /* The first and last touched pages are set bits. A run
             * starting inside the envelope cannot extend past its end. */
            if (map_version && installed > prior &&
                pos >= (dirty_first >> PAGE_SHIFT) && pos < (dirty_last >> PAGE_SHIFT)) {
                atomic64_inc(&gap_activations);
                atomic64_add(installed - prior, &gap_pages);
            }
            if (ret) goto unlock;
            pos = stop;
        }
    }
    c->installs++; c->installed_pages += installed;
unlock:
    mutex_unlock(&c->lock);
    filemap_invalidate_unlock(mapping);
    memalloc_nofs_restore(nofs);
release:
    for (n = 0; n < count; n++) source_put(plans[n]);
    kvfree(plans); plans = NULL; count = 0;
    if (ret == -EAGAIN) {
        ret = 0;
        if (++retries < 4) goto retry;
        /* Concurrent modification remains on authoritative ordinary folios. */
    }
    return ret ? ret : catalog_fill_tail(mapping, first, requested_last);
}

int idax_catalog_activate(struct address_space *mapping, pgoff_t first,
                          pgoff_t last)
{
    return catalog_activate_range(mapping, first, last, last);
}

static bool catalog_mmap_tail(struct address_space *mapping, pgoff_t first,
                              pgoff_t last)
{
    struct vm_area_struct *vma;
    loff_t size = i_size_read(mapping->host);
    pgoff_t tail = size >> PAGE_SHIFT;
    unsigned int visited = 0;
    bool allowed = true;
    if (tail_read_only) return false;
    if (!tail_exec_fallback || !tail_read || !(size & (PAGE_SIZE - 1)) ||
        !READ_ONCE(mapping->host->i_sb->s_idax_catalog) || tail < first ||
        tail >= last || catalog_range_present(mapping, tail, tail + 1)) return true;
    /* Executable loaders fault the final data page before running text. Keep
     * ordinary file readahead for that mapping family. The tree already owns
     * the VMA lifetimes; no inode flag or extra retained reference is needed.
     * A larger alias set uses the same ordinary path after bounded inspection. */
    i_mmap_lock_read(mapping);
    vma_interval_tree_foreach(vma, &mapping->i_mmap, 0, ULONG_MAX) {
        if ((READ_ONCE(vma->vm_flags) & VM_EXEC) || ++visited == 16) {
            allowed = false;
            break;
        }
    }
    i_mmap_unlock_read(mapping);
    return allowed;
}

/* A speculative activation window is prepared only when its immediate
 * fault-around window has a gap; a sliding lookahead must not reinstall its
 * tail at every fault. Reads continue checking their complete known request. */
int idax_catalog_fault(struct address_space *mapping, pgoff_t first, pgoff_t last)
{
    pgoff_t fault_last = min_t(pgoff_t, (first & ~15UL) + 16, last);
    if (!READ_ONCE(mapping->host->i_sb->s_idax_catalog)) return 0;
    if (mapping_idax_native(mapping) &&
        catalog_range_present(mapping, first, fault_last)) return 0;
    /* Source descriptors may cover a confirmed stream's lookahead. EOF
     * folios perform real I/O. Read-only tail mode leaves mmap's ordinary
     * EOF fault and file readahead together; other modes clip to fault-around. */
    return catalog_activate_range(mapping, first, last,
        catalog_mmap_tail(mapping, first, fault_last) ? fault_last : 0);
}

/* One device reference and MMIO validation per immutable binding, shared by
 * every catalog extent. Device-page references still track each live extent. */
static struct native_binding *catalog_binding_get(struct native_catalog *c, struct idax_extent *e)
{
    struct idax_device *d = c->dev;
    struct native_binding *b = xa_load(&c->bindings, e->binding), *old;
    int ret;
    lockdep_assert_held(&d->lock);
    if (!e->length || !PAGE_ALIGNED(e->logical | e->offset | e->length) ||
        e->binding >= IDAX_MAX_BINDINGS || e->offset & IDAX_OFFSET_REPEAT) return ERR_PTR(-EINVAL);
    if (!b || b->extent.generation != e->generation) {
        if (!idax_binding_read(d, e->binding, IDAX_READY) ||
            idax_binding_read(d, e->binding, IDAX_FLAGS) & (IDAX_BINDING_POOL | IDAX_BINDING_WRITABLE) ||
            idax_binding_read(d, e->binding, IDAX_GENERATION) != e->generation) return ERR_PTR(-ESTALE);
        b = kzalloc(sizeof(*b), GFP_KERNEL);
        if (!b) return ERR_PTR(-ENOMEM);
        b->dev = d; b->extent = *e;
        b->base = idax_binding_read(d, e->binding, IDAX_OFFSET);
        b->length = idax_binding_read(d, e->binding, IDAX_LENGTH);
        refcount_set(&b->refs, 1);
        INIT_WORK(&b->release, native_binding_release);
        ret = idax_binding_ref(d, e, true);
        if (ret) { kfree(b); return ERR_PTR(ret); }
        binding_density_init(b);
        old = xa_store(&c->bindings, e->binding, b, GFP_KERNEL);
        if (xa_is_err(old)) { ret = xa_err(old); native_binding_put(b); return ERR_PTR(ret); }
        if (old) old->registry = NULL;
        b->registry = &c->bindings;
    } else refcount_inc(&b->refs);
    if (e->offset < b->base || e->offset - b->base >= b->length ||
        e->length > b->length - (e->offset - b->base)) { native_binding_put(b); return ERR_PTR(-EINVAL); }
    return b;
}

static struct native_source *catalog_source(struct native_catalog *c, struct idax_extent *e,
                                             bool active, bool wide)
{
    struct idax_device *d = c->dev;
    struct native_binding *b = catalog_binding_get(c, e);
    struct native_source *s;
    int ret;
    if (IS_ERR(b)) return ERR_CAST(b);
    s = kzalloc(sizeof(*s), GFP_KERNEL);
    if (!s) { native_binding_put(b); return ERR_PTR(-ENOMEM); }
    s->dev = d; s->extent = *e; s->binding = b;
    s->wide_policy = wide;
    refcount_set(&s->refs, 1);
    INIT_DELAYED_WORK(&s->release, native_source_release);
    atomic64_add(ksize(s), &source_bytes);
    ret = active ? source_get_pages(s) : 0;
    if (ret) { source_put(s); return ERR_PTR(ret); }
    return s;
}

/* The frozen mount keeps the catalog alive. Its binding reference pins the
 * immutable device record; each new source still owns its device-page range. */
static struct native_source *catalog_handoff_source(struct idax_device *d,
        struct super_block *sb, struct idax_extent *extent, bool wide)
{
    struct native_catalog *c = sb->s_idax_catalog;
    lockdep_assert_held(&d->lock);
    if (!c) return NULL;
    if (c->dev != d) return ERR_PTR(-EXDEV);
    return catalog_source(c, extent, true, wide);
}

long idax_native_catalog_ioctl(struct idax_device *d, unsigned int cmd, void __user *arg)
{
    struct idax_catalog_request a;
    struct native_catalog *c;
    struct file *file;
    struct super_block *sb;
    unsigned int n, nofs;
    int ret = 0;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (a.count > 8192 || (a.flags > 1 &&
        !(cmd == IDAX_NATIVE_CHANGES && profile && a.flags <= 3))) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    nofs = memalloc_nofs_save();
    sb = file_inode(file)->i_sb;
    if (strcmp(sb->s_type->name, "ext4")) { ret = -EINVAL; goto put; }
    c = sb->s_idax_catalog;
    if (cmd == IDAX_NATIVE_CATALOG) {
        if (sb->s_writers.frozen != SB_FREEZE_COMPLETE) { ret = -EBUSY; goto put; }
        if (!c) {
            c = kzalloc(sizeof(*c), GFP_KERNEL);
            if (!c) { ret = -ENOMEM; goto put; }
            mutex_init(&c->lock);
            spin_lock_init(&c->journal_lock);
            xa_init_flags(&c->inodes, XA_FLAGS_LOCK_IRQ);
            lockdep_set_class(&c->inodes.xa_lock, &catalog_inodes_key);
            xa_init(&c->bindings); c->dev = d; c->epoch = 1;
            sb->s_idax_catalog = c;
        }
        if (c->dev != d) { ret = -EXDEV; goto put; }
        mutex_lock(&d->lock);
        ret = prepare_retire_queue(d);
        mutex_unlock(&d->lock);
        if (ret) goto put;
        for (n = 0; n < a.count; n++) {
            struct idax_catalog_record r;
            struct catalog_inode *ci, *old;
            struct idax_extent *extents;
            unsigned int j;
            if (copy_from_user(&r, (void __user *)(unsigned long)a.rows + n * sizeof(r), sizeof(r))) { ret = -EFAULT; break; }
            if (r.count > IDAX_MAX_EXTENTS) { ret = -EINVAL; break; }
            ci = kvzalloc(struct_size(ci, extents, r.count), GFP_KERNEL);
            if (!ci) { ret = -ENOMEM; break; }
            ci->generation = r.generation;
            if (!r.ino && r.count) {
                ci->seeded = true;
                ci->state.seeds = kvcalloc(r.count, sizeof(*ci->state.seeds), GFP_KERNEL);
                if (!ci->state.seeds) { kvfree(ci); ret = -ENOMEM; break; }
            }
            extents = vmemdup_array_user(u64_to_user_ptr(r.extents), r.count, sizeof(*extents));
            if (IS_ERR(extents)) { catalog_inode_free(ci); ret = PTR_ERR(extents); break; }
            mutex_lock(&d->lock);
            for (j = 0; j < r.count; j++) {
                struct native_binding *binding;
                struct idax_extent *e = &extents[j];
                u64 coverage = tail_read && r.ino ? ALIGN(r.size, PAGE_SIZE) : r.size;
                if (r.size > LLONG_MAX || e->logical > r.size || e->length > coverage - e->logical ||
                    (j && e->logical < extents[j-1].logical + extents[j-1].length)) { ret = -EINVAL; break; }
                if (ci->seeded) {
                    struct native_source *s = catalog_source(c, e, true, true);
                    if (IS_ERR(s)) { ret = PTR_ERR(s); break; }
                    ci->state.seeds[ci->count] = s;
                    binding = s->binding;
                } else {
                    binding = catalog_binding_get(c, e);
                    if (IS_ERR(binding)) { ret = PTR_ERR(binding); break; }
                }
                ci->extents[ci->count++] = (struct catalog_extent){ .binding = binding,
                    .logical = e->logical, .offset = e->offset, .length = e->length };
                if (!ci->seeded) binding_density_update(binding, e->offset, e->length, 1);
            }
            mutex_unlock(&d->lock);
            kvfree(extents);
            if (ret) { catalog_inode_free(ci); break; }
            mutex_lock(&c->lock);
            ret = xa_reserve_irq(&c->inodes, r.ino, GFP_NOFS);
            if (ret) { mutex_unlock(&c->lock); catalog_inode_free(ci); break; }
            xa_lock_irq(&c->inodes);
            old = xa_load(&c->inodes, r.ino);
            if (old && !xa_is_zero(old)) {
                ci->mapping = old->mapping;
                ci->accessed = old->accessed;
            }
            old = __xa_store(&c->inodes, r.ino, ci, GFP_NOWAIT);
            xa_unlock_irq(&c->inodes);
            if (xa_is_err(old)) { ret = xa_err(old); mutex_unlock(&c->lock); catalog_inode_free(ci); break; }
            if (old) {
                /* xa_store preserves marks. Access history survives a new
                 * immutable version; its dirty interval ends at publication. */
                if (old->dirty) catalog_dirty_mark(c, r.ino, false);
                c->bytes -= catalog_inode_bytes(old);
            }
            c->bytes += catalog_inode_bytes(ci);
            mutex_unlock(&c->lock);
            catalog_inode_free(old);
        }
        mutex_lock(&c->lock);
        WRITE_ONCE(c->epoch, c->epoch + 1);
        mutex_unlock(&c->lock);
    } else if (cmd == IDAX_NATIVE_CHANGES) {
        struct catalog_inode *ci;
        struct idax_catalog_change *rows;
        unsigned long ino = a.cursor;
        unsigned int count = 0;
        bool accessed = a.flags & 1;
        /* Diagnostic full traversal independently checks the maintained
         * marks after writes, publication and inode lifecycle operations. */
        bool full_scan = a.flags & 2;
        xa_mark_t mark = full_scan ? XA_PRESENT : accessed ? CATALOG_ACCESSED : CATALOG_DIRTY;
        if (!c) { ret = -ENOENT; goto put; }
        rows = kvmalloc_array(a.count, sizeof(*rows), GFP_KERNEL);
        if (!rows) { ret = -ENOMEM; goto put; }
        mutex_lock(&c->lock);
        for (ci = xa_find(&c->inodes, &ino, ULONG_MAX, mark); ci;
             ci = xa_find_after(&c->inodes, &ino, ULONG_MAX, mark)) {
            struct idax_catalog_change r;
            if (full_scan && !(accessed ? ci->accessed : ci->dirty)) continue;
            if (count == a.count) break;
            r = (struct idax_catalog_change){ .ino=ino, .generation=ci->generation,
                .first=catalog_dirty_first(ci), .last=catalog_dirty_last(ci) };
            rows[count++] = r;
        }
        a.cursor = ino; a.count = count;
        mutex_unlock(&c->lock);
        if (copy_to_user(u64_to_user_ptr(a.rows), rows, count * sizeof(*rows))) ret = -EFAULT;
        kvfree(rows);
    } else if (cmd == IDAX_NATIVE_CATALOG_STATE) {
        u64 values[12];
        struct native_binding *binding;
        unsigned long index;
        u64 count = 0;
        if (!c || (a.count != 8 && a.count != ARRAY_SIZE(values))) { ret = -EINVAL; goto put; }
        mutex_lock(&c->lock);
        values[0] = c->bytes;
        values[1] = native_xarray_bytes(rcu_dereference_raw(c->inodes.xa_head));
        values[3] = c->installs; values[4] = c->installed_pages; values[5] = c->dirty_events;
        mutex_unlock(&c->lock);
        mutex_lock(&d->lock);
        xa_for_each(&c->bindings, index, binding) count++;
        mutex_unlock(&d->lock);
        values[2] = count; values[6] = atomic64_read(&source_bytes); values[7] = atomic64_read(&entry_bytes);
        xa_lock_irq(&c->inodes);
        values[8] = c->resident_members; values[9] = c->live_members;
        values[10] = c->range_transitions; values[11] = c->range_batches;
        xa_unlock_irq(&c->inodes);
        if (copy_to_user(u64_to_user_ptr(a.rows), values, a.count * sizeof(*values))) ret = -EFAULT;
    } else { ret = -EINVAL; }
    if (!ret && copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
put:
    memalloc_nofs_restore(nofs);
    fput(file);
    return ret;
}
