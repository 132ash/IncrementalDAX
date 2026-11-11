// SPDX-License-Identifier: GPL-2.0-only
/* Subsection-sized FS_DAX registration. Once published, descriptors and their
 * direct-map addresses stay stable until device teardown, including after a
 * binding is retired. No PTE/GUP user can race descriptor destruction. */
#include <linux/ktime.h>
#include <linux/sizes.h>
#include <linux/sched/mm.h>
#include <linux/moduleparam.h>
#include "view.h"

/* Same GPL-exported RCU nesting API used by checkpoint freeze. Registration
 * takes mem_hotplug_lock, whose first writer after idle waits for an RCU GP.
 * Expedite that GP only during a cache miss; retain every synchronization. */
#ifdef CONFIG_TREE_RCU
extern void rcu_expedite_gp(void);
extern void rcu_unexpedite_gp(void);
#else
static inline void rcu_expedite_gp(void) { }
static inline void rcu_unexpedite_gp(void) { }
#endif
static bool expedited_memmap = true;
module_param(expedited_memmap, bool, 0444);
MODULE_PARM_DESC(expedited_memmap, "Expedite RCU grace periods during sparse FS_DAX registration");

int idax_map_pages(struct idax_device *d, u64 offset, u64 length)
{
    u64 pos, end, started;
    int ret = 0;

    if (!length || offset >= d->capacity || length > d->capacity - offset)
        return -ERANGE;
    if (!d->lazy_memmap)
        return 0;
    end = ALIGN(offset + length, SZ_2M);
    for (pos = round_down(offset, (u64)SZ_2M); pos < end; pos += SZ_2M) {
        struct dev_pagemap *map;
        void *address;
        unsigned int noio;
        unsigned long index = pos / SZ_2M;

        if (xa_load(&d->page_maps, index))
            continue;
        mutex_lock(&d->page_map_lock);
        /* Called only during control setup, never under filesystem, mapping
         * or upper locks. NOIO additionally avoids registration writeback. */
        noio = memalloc_noio_save();
        if (xa_load(&d->page_maps, index))
            goto next;
        started = ktime_get_ns();
        map = devm_kzalloc(&d->pci->dev, sizeof(*map), GFP_KERNEL);
        if (!map) { ret = -ENOMEM; goto next; }
        map->range.start = d->physical + pos;
        map->range.end = map->range.start + SZ_2M - 1;
        map->nr_range = 1;
        map->type = MEMORY_DEVICE_FS_DAX;
        map->owner = d;
        if (expedited_memmap)
            rcu_expedite_gp();
        address = devm_memremap_pages(&d->pci->dev, map);
        if (expedited_memmap)
            rcu_unexpedite_gp();
        if (IS_ERR(address)) {
            ret = PTR_ERR(address);
            devm_kfree(&d->pci->dev, map);
            goto next;
        }
        ret = xa_err(xa_store(&d->page_maps, index, map, GFP_KERNEL));
        if (ret) {
            devm_memunmap_pages(&d->pci->dev, map);
            devm_kfree(&d->pci->dev, map);
            goto next;
        }
        atomic64_add(SZ_2M / PAGE_SIZE, &d->mapped_pages);
        atomic64_inc(&d->page_map_misses);
        atomic64_add(ktime_get_ns() - started, &d->page_map_ns);
next:
        memalloc_noio_restore(noio);
        mutex_unlock(&d->page_map_lock);
        if (ret)
            break;
    }
    return ret;
}
