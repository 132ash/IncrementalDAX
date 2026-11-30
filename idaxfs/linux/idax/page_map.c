// SPDX-License-Identifier: GPL-2.0-only
/* FS_DAX descriptors follow immutable source ranges in 2 MiB subsections.
 * Adjacent missing subsections of one source share a registration and retire
 * together. Sources own references independently of PTE/GUP page references.
 * Legacy views and writable pools retain device-lifetime registrations. */
#include <linux/ktime.h>
#include <linux/uaccess.h>
#include <linux/sizes.h>
#include <linux/sched/mm.h>
#include <linux/moduleparam.h>
#include "view.h"
#include "page_map.h"

/* Registration and removal take mem_hotplug_lock. Expedite its grace periods
 * on this control path while retaining all normal RCU synchronization. */
#ifdef CONFIG_TREE_RCU
extern void rcu_expedite_gp(void);
extern void rcu_unexpedite_gp(void);
#else
static inline void rcu_expedite_gp(void) { }
static inline void rcu_unexpedite_gp(void) { }
#endif
static bool expedited_memmap = true;
module_param(expedited_memmap, bool, 0444);
MODULE_PARM_DESC(expedited_memmap, "Expedite RCU grace periods during sparse FS_DAX registration and removal");

struct idax_page_map {
    struct dev_pagemap pgmap;
    struct idax_device *dev;
    struct delayed_work release;
    unsigned long index, subsections;
    u64 refs;
    bool permanent, release_queued;
};

static bool pages_busy(struct idax_page_map *map)
{
    unsigned long first = PHYS_PFN(map->pgmap.range.start), i;

    for (i = 0; i < map->subsections * (SZ_2M / PAGE_SIZE); i++)
        if (page_ref_count(pfn_to_page(first + i)) != 1)
            return true;
    return false;
}

static void put_owner_refs(struct idax_page_map *map)
{
    unsigned long first = PHYS_PFN(map->pgmap.range.start), i;

    if (map->permanent)
        return;
    /* Only this owner can perform the final 1 -> 0 transition. Complete
     * every FS_DAX folio finalizer before removing any page descriptors. */
    for (i = 0; i < map->subsections * (SZ_2M / PAGE_SIZE); i++)
        folio_put(page_folio(pfn_to_page(first + i)));
}

static void destroy_map_locked(struct idax_page_map *map)
{
    struct idax_device *d = map->dev;
    unsigned long index;
    unsigned int noio;

    lockdep_assert_held(&d->page_map_lock);
    /* No source can publish a new PTE while refs is zero. Removal also drains
     * get_dev_pagemap() references and RCU readers before freeing descriptors.
     * Keeping page_map_lock across removal excludes reuse of this subsection
     * until its old direct map and pgmap registry entry have both disappeared. */
    noio = memalloc_noio_save();
    for (index = map->index; index < map->index + map->subsections; index++)
        xa_erase(&d->page_maps, index);
    put_owner_refs(map);
    if (expedited_memmap)
        rcu_expedite_gp();
    memunmap_pages(&map->pgmap);
    if (expedited_memmap)
        rcu_unexpedite_gp();
    atomic64_sub(map->subsections * (SZ_2M / PAGE_SIZE), &d->mapped_pages);
    kfree(map);
    memalloc_noio_restore(noio);
}

static void release_map(struct work_struct *work)
{
    struct idax_page_map *map = container_of(to_delayed_work(work),
                                             struct idax_page_map, release);
    struct idax_device *d = map->dev;

    mutex_lock(&d->page_map_lock);
    if (map->refs || map->permanent) {
        map->release_queued = false;
        mutex_unlock(&d->page_map_lock);
        return;
    }
    if (pages_busy(map)) {
        queue_delayed_work(d->native_retire_queue, &map->release, msecs_to_jiffies(20));
        mutex_unlock(&d->page_map_lock);
        return;
    }
    destroy_map_locked(map);
    mutex_unlock(&d->page_map_lock);
}

static void put_map_locked(struct idax_page_map *map)
{
    lockdep_assert_held(&map->dev->page_map_lock);
    if (WARN_ON(!map->refs))
        return;
    map->refs--;
    if (!map->refs && !map->permanent && !map->release_queued) {
        map->release_queued = true;
        /* Coalesce source retirement outside the syscall which drops its
         * last cache entry. Memory hotplug removal can issue global TLB work. */
        queue_delayed_work(map->dev->native_retire_queue, &map->release, msecs_to_jiffies(20));
    }
}

static struct idax_page_map *create_map_locked(struct idax_device *d,
                                               unsigned long index,
                                               unsigned long subsections,
                                               bool permanent)
{
    struct idax_page_map *map;
    void *address;
    u64 started = ktime_get_ns();
    int ret;

    lockdep_assert_held(&d->page_map_lock);
    map = kzalloc(sizeof(*map), GFP_KERNEL);
    if (!map)
        return ERR_PTR(-ENOMEM);
    map->dev = d;
    map->index = index;
    map->subsections = subsections;
    map->permanent = permanent;
    INIT_DELAYED_WORK(&map->release, release_map);
    map->pgmap.range.start = d->physical + index * (u64)SZ_2M;
    map->pgmap.range.end = map->pgmap.range.start + subsections * (u64)SZ_2M - 1;
    map->pgmap.nr_range = 1;
    map->pgmap.type = MEMORY_DEVICE_FS_DAX;
    map->pgmap.owner = d;
    if (expedited_memmap)
        rcu_expedite_gp();
    address = memremap_pages(&map->pgmap, dev_to_node(&d->pci->dev));
    if (expedited_memmap)
        rcu_unexpedite_gp();
    if (IS_ERR(address)) {
        ret = PTR_ERR(address);
        goto free_map;
    }
    if (!permanent) {
        unsigned long first = PHYS_PFN(map->pgmap.range.start), i;

        /* FS_DAX initializes these pages at zero references. Establish one
         * pgmap owner before publishing this range to native sources. All
         * overlapping sources share this baseline; PTE/GUP refs add to it. */
        for (i = 0; i < subsections * (SZ_2M / PAGE_SIZE); i++)
            page_ref_inc(pfn_to_page(first + i));
    }
    ret = xa_err(xa_store_range(&d->page_maps, index, index + subsections - 1,
                               map, GFP_KERNEL));
    if (ret) {
        unsigned long at;

        /* A range store may have published a prefix before allocation fails.
         * This whole interval was absent while page_map_lock was held. */
        for (at = index; at < index + subsections; at++)
            xa_erase(&d->page_maps, at);
        put_owner_refs(map);
        memunmap_pages(&map->pgmap);
        goto free_map;
    }
    atomic64_add(subsections * (SZ_2M / PAGE_SIZE), &d->mapped_pages);
    atomic64_inc(&d->page_map_misses);
    atomic64_add(ktime_get_ns() - started, &d->page_map_ns);
    return map;
free_map:
    kfree(map);
    return ERR_PTR(ret);
}

static int map_pages(struct idax_device *d, u64 offset, u64 length,
                     bool permanent)
{
    unsigned long first, end, index;
    unsigned int noio;
    int ret = 0;

    if (!length || offset >= d->capacity || length > d->capacity - offset)
        return -ERANGE;
    if (!d->lazy_memmap)
        return permanent ? 0 : -EOPNOTSUPP;
    first = offset / SZ_2M;
    end = DIV_ROUND_UP_ULL(offset + length, SZ_2M);
    mutex_lock(&d->page_map_lock);
    /* Called during control setup before inode, mapping and upper locks. */
    noio = memalloc_noio_save();
    for (index = first; index < end; index++) {
        struct idax_page_map *map = xa_load(&d->page_maps, index);

        if (!map) {
            unsigned long next = index + 1;

            /* Native sources register their contiguous missing range once;
             * references to any of its subsections retain the whole pgmap. */
            if (!permanent)
                while (next < end && !xa_load(&d->page_maps, next))
                    next++;
            map = create_map_locked(d, index, next - index, permanent);
        }
        if (IS_ERR(map)) {
            ret = PTR_ERR(map);
            break;
        }
        /* Legacy mappings use a zero refcount baseline and remain until
         * device teardown. They cannot share descriptors with native maps
         * whose owner reference controls asynchronous source retirement. */
        if (map->permanent != permanent) {
            ret = -EBUSY;
            break;
        }
        if (!permanent) {
            if (map->refs == U64_MAX) {
                ret = -EOVERFLOW;
                break;
            }
            map->refs++;
        }
    }
    if (ret && !permanent)
        while (index > first)
            put_map_locked(xa_load(&d->page_maps, --index));
    memalloc_noio_restore(noio);
    mutex_unlock(&d->page_map_lock);
    return ret;
}

int idax_map_pages(struct idax_device *d, u64 offset, u64 length)
{
    return map_pages(d, offset, length, true);
}

int idax_get_pages(struct idax_device *d, u64 offset, u64 length)
{
    return map_pages(d, offset, length, false);
}

void idax_put_pages(struct idax_device *d, u64 offset, u64 length)
{
    unsigned long index, end;

    if (WARN_ON(!length || offset >= d->capacity ||
                length > d->capacity - offset))
        return;
    if (!d->lazy_memmap)
        return;
    end = DIV_ROUND_UP_ULL(offset + length, SZ_2M);
    mutex_lock(&d->page_map_lock);
    for (index = offset / SZ_2M; index < end; index++) {
        struct idax_page_map *map = xa_load(&d->page_maps, index);

        if (WARN_ON(!map || map->permanent))
            continue;
        put_map_locked(map);
    }
    mutex_unlock(&d->page_map_lock);
}

bool idax_pages_busy(struct idax_device *d, u64 offset, u64 length)
{
    unsigned long first, pages, i;
    bool busy = true;

    if (WARN_ON(!length || offset >= d->capacity ||
                length > d->capacity - offset ||
                !IS_ALIGNED(offset | length, PAGE_SIZE) || !d->lazy_memmap))
        return true;
    first = PHYS_PFN(d->physical + offset);
    pages = length >> PAGE_SHIFT;
    mutex_lock(&d->page_map_lock);
    for (i = 0; i < pages; i++) {
        unsigned long index = (offset + (i << PAGE_SHIFT)) / SZ_2M;
        struct idax_page_map *map = xa_load(&d->page_maps, index);

        if (WARN_ON(!map || map->permanent || !map->refs))
            break;
        if (page_ref_count(pfn_to_page(first + i)) != 1)
            break;
    }
    if (i == pages)
        busy = false;
    mutex_unlock(&d->page_map_lock);
    return busy;
}

/* Snapshot the actually registered descriptor groups, including groups whose
 * final release is queued. No body mapping or registration occurs here. */
long idax_device_ranges_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_native_dump a;
    struct idax_extent *rows;
    unsigned long index;
    unsigned int count = 0;
    struct idax_page_map *map;
    int ret = 0;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (!a.count || a.count > 8192 || a.flags) return -EINVAL;
    rows = kvmalloc_array(a.count, sizeof(*rows), GFP_KERNEL);
    if (!rows) return -ENOMEM;
    index = a.cursor;
    mutex_lock(&d->page_map_lock);
    while (count < a.count && (map = xa_find(&d->page_maps, &index, ULONG_MAX, XA_PRESENT))) {
        rows[count++] = (struct idax_extent){ .logical = map->index * (u64)SZ_2M,
            .offset = map->index * (u64)SZ_2M, .length = map->subsections * (u64)SZ_2M,
            .binding = map->refs, .generation = map->permanent };
        index = map->index + map->subsections;
    }
    mutex_unlock(&d->page_map_lock);
    a.count = count; a.cursor = index;
    if (copy_to_user(u64_to_user_ptr(a.extents), rows, count * sizeof(*rows)) ||
        copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
    kvfree(rows);
    return ret;
}
