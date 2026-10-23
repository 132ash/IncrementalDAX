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
        idax_binding_ref(v->dev, e, false);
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
    if (v->dying || v->configuring || v->paused || v->checkpoint_state ||
        a.view_generation != v->generation || a.extent.logical >= v->length)
        goto out;
    /* Serialize against a complete-page write that needs no old source data. */
    if (v->upper)
        mutex_lock(&v->upper->lock);
    if (v->upper && xa_load(&v->upper->pages, a.extent.logical >> PAGE_SHIFT))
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
    ret = idax_binding_ref(d, &a.extent, true);
    if (ret)
        goto unlock_upper;
    held = true;
    start = idax_binding_read(d, a.extent.binding, IDAX_OFFSET);
    length = idax_binding_read(d, a.extent.binding, IDAX_LENGTH);
    ret = -ERANGE;
    if (a.extent.offset < start || a.extent.offset - start >= length ||
        PAGE_SIZE > length - (a.extent.offset - start))
        goto unlock_upper;
    ready = kmemdup(&a.extent, sizeof(*ready), GFP_KERNEL);
    ret = -ENOMEM;
    if (!ready)
        goto unlock_upper;
    ret = xa_err(xa_store(&v->ready_pages, a.extent.logical >> PAGE_SHIFT, ready, GFP_KERNEL));
    if (!ret) {
        held = false;
        ready = NULL;
    }
unlock_upper:
    if (v->upper)
        mutex_unlock(&v->upper->lock);
    if (held)
        idax_binding_ref(d, &a.extent, false);
    kfree(ready);
out:
    mutex_unlock(&d->lock);
    return ret;
}
