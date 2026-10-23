// SPDX-License-Identifier: GPL-2.0-only
/* Pause-window handoff. The controller stops application tasks first; kernel
 * writeback remains runnable. No filesystem format or host paths are parsed. */
#include <linux/file.h>
#include <linux/fs/super.h>
#include <linux/uaccess.h>
#include "view.h"
#include "protocol.h"

static int prepare(struct idax_view *v, struct idax_checkpoint *a)
{
    struct super_block *sb;
    struct file *file;
    int ret;
    if (v->checkpoint_state)
        return a->generation == v->checkpoint_generation ? 0 : -ESTALE;
    if (!v->upper || a->generation != v->generation + 1)
        return -ESTALE;
    file = fget(a->fd);
    if (!file)
        return -EBADF;
    sb = file_inode(file)->i_sb;
    if (sb->s_bdev != v->disk->part0 || !sb->s_op->freeze_fs || sb_rdonly(sb)) {
        ret = -EINVAL;
        goto put;
    }
    ret = dax_private_quiesce(sb, &v->scanned_inodes);
    if (ret)
        goto put;
    ret = freeze_super(sb, FREEZE_HOLDER_USERSPACE, NULL);
    if (ret)
        goto put;
    flush_workqueue(v->io_queue);
    ret = idax_upper_flush(v->upper);
    if (ret) {
        thaw_super(sb, FREEZE_HOLDER_USERSPACE, NULL);
        goto put;
    }
    WRITE_ONCE(v->paused, true);
    v->checkpoint_mount = file;
    v->checkpoint_state = 1;
    v->checkpoint_generation = a->generation;
    return 0;
put:
    fput(file);
    return ret;
}

static int dump(struct idax_view *v, struct idax_checkpoint *a)
{
    struct idax_change *changes;
    int count, ret = 0;
    if (v->checkpoint_state != 1 && v->checkpoint_state != 2)
        return -EINVAL;
    if (a->count < v->upper->count)
        return -ENOSPC;
    changes = kvmalloc_array(v->upper->count, sizeof(*changes), GFP_KERNEL);
    if (!changes)
        return -ENOMEM;
    count = idax_upper_dump(v->upper, changes, a->count);
    if (count < 0)
        ret = count;
    else if (copy_to_user(u64_to_user_ptr(a->entries), changes, count * sizeof(*changes)))
        ret = -EFAULT;
    a->count = v->upper->count;
    kvfree(changes);
    return ret;
}

/* Merge only changed 4K pages into a compact runtime extent array. Persisted
 * storage indices live on the host; runtime GPA records never become identity. */
static void append(struct idax_extent *out, u32 *count, struct idax_extent e)
{
    struct idax_extent *last = *count ? &out[*count - 1] : NULL;
    if (last && last->logical + last->length == e.logical &&
        last->offset + last->length == e.offset &&
        last->binding == e.binding && last->generation == e.generation)
        last->length += e.length;
    else
        out[(*count)++] = e;
}

static int install(struct idax_view *v, struct idax_checkpoint *a)
{
    struct idax_extent *delta = NULL, *next = NULL, *old;
    struct idax_change *changes = NULL;
    struct idax_upper *fresh, *previous;
    struct file *file;
    u32 count = 0, i, n = 0, held = 0, old_count;
    dev_t dev;
    int ret = -EINVAL;
    u64 logical;
    if (v->checkpoint_state == 3)
        return 0;
    if (v->checkpoint_state != 2 || a->count != v->upper->count ||
        a->count > IDAX_MAX_EXTENTS)
        return -EINVAL;
    delta = memdup_array_user(u64_to_user_ptr(a->entries), a->count, sizeof(*delta));
    if (IS_ERR(delta))
        return PTR_ERR(delta);
    changes = kvmalloc_array(a->count, sizeof(*changes), GFP_KERNEL);
    /* A fixed view-size cap bounds this temporary runtime compilation. */
    next = kvmalloc_array(v->length >> PAGE_SHIFT, sizeof(*next), GFP_KERNEL);
    if (!changes || !next) {
        ret = -ENOMEM;
        goto out;
    }
    idax_upper_dump(v->upper, changes, a->count);
    for (i = 0; i < a->count; i++) {
        struct idax_extent *e = &delta[i];
        u64 start, length, layer, file_offset;
        if (e->logical != changes[i].logical || e->length != PAGE_SIZE ||
            !PAGE_ALIGNED(e->offset) || e->binding >= IDAX_MAX_BINDINGS)
            goto out;
        /* Acquire under device lock because the MMIO select registers are
         * shared with ordinary view creation and teardown. */
        mutex_lock(&v->dev->lock);
        ret = idax_binding_ref(v->dev, e, true);
        start = idax_binding_read(v->dev, e->binding, IDAX_OFFSET);
        length = idax_binding_read(v->dev, e->binding, IDAX_LENGTH);
        layer = idax_binding_read(v->dev, e->binding, IDAX_LAYER);
        file_offset = idax_binding_read(v->dev, e->binding, IDAX_FILE_OFFSET);
        mutex_unlock(&v->dev->lock);
        if (ret)
            goto out;
        held++;
        ret = -ERANGE;
        if (e->offset < start || e->offset - start >= length ||
            PAGE_SIZE > length - (e->offset - start) ||
            layer != a->sealed_layer ||
            file_offset + e->offset - start != changes[i].offset)
            goto out;
    }
    for (logical = 0; logical < v->length; logical += PAGE_SIZE) {
        struct idax_extent e;
        if (n < a->count && delta[n].logical == logical)
            e = delta[n++];
        else {
            const struct idax_extent *source = idax_lookup(v, logical);
            e = *source;
            e.offset += logical - e.logical;
            e.logical = logical;
            e.length = PAGE_SIZE;
        }
        append(next, &count, e);
    }
    ret = -ENOSPC;
    if (count > IDAX_MAX_EXTENTS)
        goto out;
    file = fget(a->fd);
    ret = -EBADF;
    if (!file)
        goto out;
    ret = -EINVAL;
    if (!S_ISBLK(file_inode(file)->i_mode) || !(file->f_mode & FMODE_WRITE)) {
        fput(file);
        goto out;
    }
    dev = file_inode(file)->i_rdev;
    fput(file);
    if (MAJOR(dev) == v->dev->major)
        goto out;
    fresh = idax_upper_open(dev, v->length >> PAGE_SHIFT);
    if (IS_ERR(fresh)) {
        ret = PTR_ERR(fresh);
        goto out;
    }
    /* Acquire the merged view before releasing either old or temporary refs. */
    mutex_lock(&v->dev->lock);
    for (i = 0; i < count; i++) {
        ret = idax_binding_ref(v->dev, &next[i], true);
        if (ret)
            break;
    }
    if (ret) {
        while (i--)
            idax_binding_ref(v->dev, &next[i], false);
        mutex_unlock(&v->dev->lock);
        idax_upper_close(fresh);
        goto out;
    }
    old = v->extents;
    old_count = v->count;
    previous = v->upper;
    v->extents = next;
    v->count = count;
    v->upper = fresh;
    v->generation = a->generation;
    v->checkpoint_state = 3;
    idax_release_ready(v);
    next = NULL;
    for (i = 0; i < old_count; i++)
        idax_binding_ref(v->dev, &old[i], false);
    mutex_unlock(&v->dev->lock);
    kvfree(old);
    idax_upper_close(previous); /* all file PTEs were revoked by PREPARE */
    ret = 0;
out:
    mutex_lock(&v->dev->lock);
    while (held--)
        idax_binding_ref(v->dev, &delta[held], false);
    mutex_unlock(&v->dev->lock);
    kvfree(next);
    kvfree(changes);
    kfree(delta);
    return ret;
}

static int resume(struct idax_view *v, bool abort)
{
    struct super_block *sb;
    int ret;
    if (!v->checkpoint_state)
        return abort ? -EINVAL : 0; /* repeated finish */
    if (v->checkpoint_state != (abort ? 1 : 3))
        return -EPERM;
    sb = file_inode(v->checkpoint_mount)->i_sb;
    WRITE_ONCE(v->paused, false); /* thaw's metadata writes use the fresh upper */
    ret = thaw_super(sb, FREEZE_HOLDER_USERSPACE, NULL);
    if (ret) {
        WRITE_ONCE(v->paused, true);
        return ret;
    }
    fput(v->checkpoint_mount);
    v->checkpoint_mount = NULL;
    v->checkpoint_state = 0;
    return 0;
}

long idax_checkpoint_ioctl(struct idax_device *d, unsigned int cmd, void __user *arg)
{
    struct idax_checkpoint a;
    struct idax_view *v;
    int ret = -EINVAL;
    if (copy_from_user(&a, arg, sizeof(a)))
        return -EFAULT;
    mutex_lock(&d->lock);
    if (a.id >= IDAX_MAX_VIEWS || !(v = d->views[a.id])) {
        ret = -ENOENT;
        goto unlock;
    }
    if (v->dying || v->configuring) {
        ret = -EBUSY;
        goto unlock;
    }
    if (cmd != IDAX_PREPARE && cmd != IDAX_CHECKPOINT_STATUS &&
        a.generation != v->checkpoint_generation) {
        ret = -ESTALE;
        goto unlock;
    }
    v->configuring = true;
    mutex_unlock(&d->lock);
    switch (cmd) {
    case IDAX_PREPARE: ret = prepare(v, &a); break;
    case IDAX_DETACH:
        if (v->checkpoint_state == 1) {
            idax_upper_detach(v->upper);
            v->checkpoint_state = 2;
        }
        ret = v->checkpoint_state == 2 ? 0 : -EINVAL;
        break;
    case IDAX_DUMP: ret = dump(v, &a); break;
    case IDAX_INSTALL: ret = install(v, &a); break;
    case IDAX_FINISH: ret = resume(v, false); break;
    case IDAX_ABORT: ret = resume(v, true); break;
    case IDAX_CHECKPOINT_STATUS: ret = 0; break;
    }
    mutex_lock(&d->lock);
    v->configuring = false;
    a.state = v->checkpoint_state;
    a.generation = v->checkpoint_generation;
    a.scanned_inodes = v->scanned_inodes;
    if (cmd != IDAX_DUMP && v->upper)
        a.count = v->upper->count;
unlock:
    mutex_unlock(&d->lock);
    if (!ret && copy_to_user(arg, &a, sizeof(a)))
        ret = -EFAULT; /* retried transaction queries state; never rolls back */
    return ret;
}
