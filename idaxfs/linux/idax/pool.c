// SPDX-License-Identifier: GPL-2.0-only
/* Epoch slots use logical block offsets. Page references protect native users;
 * binding references protect the shared backing object and its guest address. */
#include <linux/pagemap.h>
#include <linux/moduleparam.h>
#include <linux/sched.h>
#include <linux/ktime.h>
#include <linux/sizes.h>
#include "view.h"
#include "protocol.h"
#include "handoff.h"

#ifdef CONFIG_FAULT_INJECTION
static int pool_fail_pid;
static unsigned int pool_fail_after;
module_param(pool_fail_pid, int, 0600);
module_param(pool_fail_after, uint, 0600);
MODULE_PARM_DESC(pool_fail_after, "Successful allocations before the selected PID fails once");
MODULE_PARM_DESC(pool_fail_pid, "Fail one pool allocation by this guest PID (0 disables)");
#endif

struct idax_pool_hold {
    struct delayed_work release;
    struct idax_device *dev;
    struct idax_extent extent;
    /* Unique slots acquired by this upper, retained until its native users
     * disappear. The upper lock serializes inserts before close. */
    struct xarray slots;
};

static void release_pool(struct work_struct *work)
{
    struct idax_pool_hold *hold = container_of(to_delayed_work(work),
                                                struct idax_pool_hold, release);
    struct idax_device *d = hold->dev;
    unsigned long index;
    void *entry;
    /* Keep the binding while any PTE, pipe or GUP user holds a native page
     * reference. Device pages outlive both the upper and its inode registry. */
    xa_for_each(&hold->slots, index, entry) {
        struct page *page = pfn_to_page(PHYS_PFN(d->physical + hold->extent.offset) + index);
        atomic64_inc(&d->pool_scanned);
        if (!page_ref_count(page)) {
            xa_erase(&hold->slots, index);
            atomic64_inc(&d->pool_released);
            atomic64_dec(&d->pool_pending);
        }
        cond_resched();
    }
    if (!xa_empty(&hold->slots)) {
        schedule_delayed_work(&hold->release, msecs_to_jiffies(100));
        return;
    }
    mutex_lock(&d->lock);
    WARN_ON(idax_binding_ref(d, &hold->extent, false));
    atomic64_dec(&d->pool_holds);
    mutex_unlock(&d->lock);
    xa_destroy(&hold->slots);
    kfree(hold);
}

int idax_pool_attach(struct idax_device *d, const struct idax_pool_attach *a)
{
    struct idax_extent e = { .binding = a->binding, .generation = a->generation };
    struct idax_view *v;
    struct idax_upper *u;
    u64 start, length, flags;
    struct idax_pool_hold *hold;
    int ret;
    if (a->reserved || a->id >= IDAX_MAX_VIEWS || a->binding >= IDAX_MAX_BINDINGS ||
        !(v = d->views[a->id]) || !(u = v->upper) || v->configuring || v->dying ||
        !u->resident || u->count || (v->openers && v->checkpoint_state != 3))
        return -EINVAL;
    if (u->pool_dev)
        return u->pool_binding == a->binding && u->pool_generation == a->generation ? 0 : -EBUSY;
    flags = idax_binding_read(d, a->binding, IDAX_FLAGS);
    start = idax_binding_read(d, a->binding, IDAX_OFFSET);
    length = idax_binding_read(d, a->binding, IDAX_LENGTH);
    if (flags != (IDAX_BINDING_POOL | IDAX_BINDING_WRITABLE) || length != v->length ||
        start >= d->capacity || length > d->capacity - start)
        return -EINVAL;
    if (idax_binding_read(d, a->binding, IDAX_REFS))
        return -EBUSY;
    hold = kzalloc(sizeof(*hold), GFP_KERNEL);
    if (!hold) return -ENOMEM;
    ret = idax_binding_ref(d, &e, true);
    if (ret) { kfree(hold); return ret; }
    /* Register before publishing the pool, with only the control mutex held.
     * memremap_pages takes CPU-hotplug locks: invoking it under filesystem,
     * mapping or upper locks on the first write creates a reclaim cycle. */
    ret = idax_map_pages(d, start, length);
    if (ret) {
        WARN_ON(idax_binding_ref(d, &e, false));
        kfree(hold);
        return ret;
    }
    INIT_DELAYED_WORK(&hold->release, release_pool);
    xa_init(&hold->slots);
    atomic64_inc(&d->pool_holds);
    hold->dev = d;
    hold->extent = e;
    hold->extent.offset = start;
    hold->extent.length = length;
    u->pool_hold = hold;
    u->pool_dev = d;
    u->pool_binding = a->binding;
    u->pool_generation = a->generation;
    u->pool_start = start;
    u->pool_length = length;
    return 0;
}

struct folio *idax_pool_alloc(struct idax_upper *u, u64 logical)
{
    struct folio *folio;
#ifdef CONFIG_FAULT_INJECTION
    if (u->pool_dev && READ_ONCE(pool_fail_pid) == task_pid_nr(current)) {
        if (READ_ONCE(pool_fail_after))
            WRITE_ONCE(pool_fail_after, READ_ONCE(pool_fail_after) - 1);
        else if (cmpxchg(&pool_fail_pid, task_pid_nr(current), 0) == task_pid_nr(current))
            return NULL;
    }
#endif
    if (!u->pool_dev)
        return folio_alloc(GFP_NOIO, 0);
    if (WARN_ON(logical >= u->pool_length))
        return NULL;
    folio = page_folio(pfn_to_page(PHYS_PFN(u->pool_dev->physical +
                                  u->pool_start + (logical & PAGE_MASK))));
    /* FS_DAX starts at zero; the upper owns one reference until handoff. */
    if (WARN_ON(folio_ref_count(folio)))
        return NULL;
    lockdep_assert_held_write(&u->lock);
    if (!xa_load(&u->pool_hold->slots, logical >> PAGE_SHIFT)) {
        if (xa_err(xa_store(&u->pool_hold->slots, logical >> PAGE_SHIFT,
                            xa_mk_value(1), GFP_NOIO)))
            return NULL;
        atomic64_inc(&u->pool_dev->pool_acquired);
        atomic64_inc(&u->pool_dev->pool_pending);
    }
    folio_ref_inc(folio);
    return folio;
}

/* The control mutex fixes the view and epoch. Empty slots have no file
 * aliases; touching their backing leaves every logical page shared. */
int idax_pool_prepare(struct idax_device *d, struct idax_pool_prepare *a, bool cancel)
{
    struct idax_view *v;
    struct idax_upper *u;
    u64 offset, start;
    int ret = 0;

    if (a->reserved || a->id >= IDAX_MAX_VIEWS || !(v = d->views[a->id]) ||
        !(u = v->upper) || !u->pool_dev)
        return -EINVAL;
    if (v->dying || v->configuring || v->paused)
        return -EBUSY;
    if (a->binding != u->pool_binding || a->generation != u->pool_generation)
        return -ESTALE;
    if (!a->length || a->length > SZ_16M || (a->offset | a->length) & ~PAGE_MASK ||
        a->offset >= u->pool_length || a->length > u->pool_length - a->offset)
        return -ERANGE;
    start = ktime_get_ns();
    a->prepared_pages = 0;
    down_read(&v->fault_gate);
    mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    if (cancel) {
        a->prepared_pages = idax_upper_cancel_prepared(u, a->offset, a->length);
        goto unlock;
    }
    for (offset = a->offset; offset < a->offset + a->length; offset += PAGE_SIZE) {
        ret = idax_upper_prepare_slot(u, offset);
        if (ret < 0)
            break;
        if (ret > 0) {
            ret = 0;
            continue;
        }
        WRITE_ONCE(*(u64 *)(d->address + u->pool_start + offset), 0);
        a->prepared_pages++;
    }
    if (!ret)
        ret = idax_upper_prepare_mappings(u, a->offset, a->length);
unlock:
    idax_upper_unlock(u);
    mutex_unlock(&u->mapping_lock);
    up_read(&v->fault_gate);
    if (cancel)
        idax_cancel_prepared_mappings(u, a->offset, a->length);
    a->elapsed_ns = ktime_get_ns() - start;
    return ret;
}

void idax_pool_close(struct idax_upper *u)
{
    if (!u->pool_dev) return;
    schedule_delayed_work(&u->pool_hold->release, 0);
    u->pool_hold = NULL;
}
