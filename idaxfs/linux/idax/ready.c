// SPDX-License-Identifier: GPL-2.0-only
/* Publish prepared bytes into an empty logical slot. Never replace a live
 * shared address or an upper page; neither filesystem nor source I/O runs here. */
#include <linux/uaccess.h>
#include "view.h"
#include "protocol.h"

void idax_release_ready(struct idax_view *v)
{
    struct idax_extent *e;
    unsigned long index;
    xa_for_each(&v->ready_pages, index, e) {
        kfree(e);
    }
    xa_destroy(&v->ready_pages);
}

long idax_ready_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_ready a;
    struct idax_view *v;
    struct idax_extent *ready = NULL;
    const struct idax_extent *old;
    u64 start, length;
    bool held = false;
    int ret = -ESTALE;
    if (copy_from_user(&a, arg, sizeof(a)))
        return -EFAULT;
    if (a.extent.length != PAGE_SIZE || !PAGE_ALIGNED(a.extent.logical | a.extent.offset) ||
        a.extent.binding >= IDAX_MAX_BINDINGS || !a.token)
        return -EINVAL;
    mutex_lock(&d->lock);
    if (a.id >= IDAX_MAX_VIEWS || !(v = d->views[a.id]))
        goto out;
    if (v->dying || v->configuring || v->candidate || v->paused || v->checkpoint_state ||
        a.view_generation != v->generation || a.extent.logical >= v->length)
        goto out;
    /* Acquire/register the source before taking any upper lock. Sparse
     * descriptor registration takes CPU-hotplug locks and may sleep. */
    ret = idax_view_get(v, &a.extent, 1);
    if (ret)
        goto out;
    held = true;
    ret = -ESTALE;
    /* Serialize against a complete-page write that needs no old source data. */
    if (v->upper)
        idax_upper_lock(v->upper);
    if (v->upper && idax_upper_has_page(v->upper, a.extent.logical))
        goto unlock_upper;
    old = idax_base_lookup(v, a.extent.logical);
    if (old->binding != U64_MAX || old->generation != a.token)
        goto unlock_upper;
    old = idax_lookup(v, a.extent.logical);
    if (old->binding != U64_MAX) {
        /* Exact retry is harmless; no address replacement or extra reference. */
        ret = memcmp(old, &a.extent, sizeof(*old)) ? -ESTALE : 0;
        goto unlock_upper;
    }
    if (old->generation != a.token)
        goto unlock_upper;
    start = v->bindings[a.extent.binding].start;
    length = v->bindings[a.extent.binding].length;
    ret = -ERANGE;
    if (a.extent.offset < start || a.extent.offset - start >= length ||
        PAGE_SIZE > length - (a.extent.offset - start))
        goto unlock_upper;
    ready = kmemdup(&a.extent, sizeof(*ready), GFP_NOIO);
    ret = -ENOMEM;
    if (!ready)
        goto unlock_upper;
    ret = xa_err(xa_store(&v->ready_pages, a.extent.logical >> PAGE_SHIFT, ready, GFP_NOIO));
    if (!ret) {
        held = false;
        ready = NULL;
    }
unlock_upper:
    if (v->upper)
        idax_upper_unlock(v->upper);
    if (held)
        idax_view_put(v, &a.extent, 1);
    kfree(ready);
out:
    mutex_unlock(&d->lock);
    return ret;
}
