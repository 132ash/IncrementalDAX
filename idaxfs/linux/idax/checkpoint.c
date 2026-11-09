// SPDX-License-Identifier: GPL-2.0-only
/* Pause-window handoff. The controller stops application tasks first; kernel
 * writeback remains runnable. No filesystem format or host paths are parsed. */
#include <linux/file.h>
#include <linux/fs/super.h>
#include <linux/uaccess.h>
#include <linux/rcupdate.h>
#include <linux/moduleparam.h>
#include "view.h"
#include "protocol.h"
#include "handoff.h"

/* GPL-exported by kernel/rcu/update.c; the declarations live in RCU's
 * internal header in this kernel. Tiny RCU already has immediate GPs. */
#ifdef CONFIG_TREE_RCU
extern void rcu_expedite_gp(void);
extern void rcu_unexpedite_gp(void);
#else
static inline void rcu_expedite_gp(void) { }
static inline void rcu_unexpedite_gp(void) { }
#endif

static bool expedited_freeze = true;
module_param(expedited_freeze, bool, 0444);
MODULE_PARM_DESC(expedited_freeze, "Expedite RCU grace periods during checkpoint freeze");

static int prepare(struct idax_view *v, struct idax_checkpoint *a, bool memory)
{
    struct super_block *sb;
    struct file *file;
    int ret;
    if (v->checkpoint_state)
        return a->generation == v->checkpoint_generation ? 0 : -ESTALE;
    if (v->memory_generation)
        return -EBUSY;
    if (!v->upper || a->generation != v->generation + 1)
        return -ESTALE;
    if (memory && !v->upper->pool_dev)
        return -EOPNOTSUPP;
    file = fget(a->fd);
    if (!file)
        return -EBADF;
    sb = file_inode(file)->i_sb;
    if (sb->s_bdev != v->disk->part0 || !sb->s_op->freeze_fs || sb_rdonly(sb)) {
        ret = -EINVAL;
        goto put;
    }
    /* Retired caches can drop the last inode reference and enter ext4
     * eviction. Drain them before freezing that filesystem, including cuts
     * that had no runtime STAGE call. */
    flush_work(&v->retire_work);
    ret = v->upper->resident ? idax_capture(v->upper, &v->scanned_inodes) :
        dax_private_quiesce(sb, &v->scanned_inodes);
    if (ret)
        goto put;
    idax_upper_quiesce(v->upper, true);
    /* All three freeze levels still drain their writers in VFS order. Only
     * their RCU grace periods use the expedited implementation during PREPARE. */
    if (expedited_freeze)
        rcu_expedite_gp();
    if (memory)
        WRITE_ONCE(v->memory_generation, a->generation);
    ret = memory ? freeze_super_memory(sb) :
        freeze_super(sb, FREEZE_HOLDER_USERSPACE, NULL);
    if (expedited_freeze)
        rcu_unexpedite_gp();
    if (ret) {
        WRITE_ONCE(v->memory_generation, 0);
        idax_upper_quiesce(v->upper, false);
        goto put;
    }
    flush_workqueue(v->io_queue);
    WRITE_ONCE(v->upper->io_frozen, true);
    ret = memory ? READ_ONCE(v->upper->error) : idax_upper_flush(v->upper);
    if (ret) {
        idax_upper_quiesce(v->upper, false);
        thaw_super(sb, FREEZE_HOLDER_USERSPACE, NULL);
        WRITE_ONCE(v->memory_generation, 0);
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

static int dump(struct idax_view *v, struct idax_checkpoint *a, bool memory, bool live)
{
    struct idax_change *changes;
    int count, ret = 0;
    if (!v->upper || (live ? v->checkpoint_state != 0 || a->generation != v->generation + 1 :
        v->checkpoint_state != 1 && v->checkpoint_state != 2))
        return -EINVAL;
    if (a->count > IDAX_MAX_EXTENTS)
        return -E2BIG;
    if (a->count < READ_ONCE(v->upper->count))
        return -ENOSPC;
    changes = kvmalloc_array(a->count, sizeof(*changes), GFP_KERNEL);
    if (!changes)
        return -ENOMEM;
    count = memory ? idax_upper_memory_dump(v->upper, changes, a->count) :
        idax_upper_dump(v->upper, changes, a->count);
    if (count < 0)
        ret = count;
    else if (copy_to_user(u64_to_user_ptr(a->entries), changes, count * sizeof(*changes)))
        ret = -EFAULT;
    if (count >= 0)
        a->count = count;
    kvfree(changes);
    return ret;
}

static int memory_blocks(struct idax_view *v, struct idax_checkpoint *a, bool live)
{
    struct idax_memory_block *blocks;
    int count, ret = 0;
    if (!v->upper || (live ? v->checkpoint_state || a->generation != v->generation + 1 :
        v->checkpoint_state != 1 && v->checkpoint_state != 2))
        return -EINVAL;
    if (a->count > IDAX_MAX_EXTENTS)
        return -E2BIG;
    blocks = kvmalloc_array(a->count, sizeof(*blocks), GFP_KERNEL);
    if (!blocks)
        return -ENOMEM;
    count = idax_upper_memory_blocks(v->upper, blocks, a->count, &a->scanned_inodes);
    if (count < 0)
        ret = count;
    else if (copy_to_user(u64_to_user_ptr(a->entries), blocks, count * sizeof(*blocks)))
        ret = -EFAULT;
    if (count >= 0)
        a->count = count;
    kvfree(blocks);
    return ret;
}

/* Sparse transactional replacement: allocate/validate only the changed pages.
 * Untouched base/READY mappings and their references never move. */
static int restore_aliases(struct idax_view *v)
{
    int ret;
    WRITE_ONCE(v->installer, current);
    ret = idax_restore(v->retired_upper);
    WRITE_ONCE(v->installer, NULL);
    if (ret)
        return ret; /* state 4 stays paused and the next INSTALL retries */
    idax_upper_close(v->retired_upper);
    v->retired_upper = NULL;
    v->checkpoint_state = 3;
    return 0;
}

static int install(struct idax_view *v, struct idax_checkpoint *a)
{
    struct idax_extent *delta, **updates = NULL;
    struct idax_change *changes = NULL;
    struct idax_upper *fresh, *previous;
    struct file *file;
    u32 i, held = 0;
    dev_t dev;
    int ret = -EINVAL;
    if (v->checkpoint_state == 3)
        return 0;
    if (v->checkpoint_state == 4)
        return restore_aliases(v);
    if (v->upper->pool_dev || v->upper->lazy_handoff || !xa_empty(&v->chunks))
        return -EOPNOTSUPP;
    if (v->checkpoint_state != 2 || a->count != v->upper->count ||
        a->count > IDAX_MAX_EXTENTS)
        return -EINVAL;
    delta = vmemdup_array_user(u64_to_user_ptr(a->entries), a->count, sizeof(*delta));
    if (IS_ERR(delta))
        return PTR_ERR(delta);
    changes = kvmalloc_array(a->count, sizeof(*changes), GFP_KERNEL);
    updates = kvcalloc(a->count, sizeof(*updates), GFP_KERNEL);
    if (!changes || !updates) {
        ret = -ENOMEM;
        goto out;
    }
    idax_upper_dump(v->upper, changes, a->count);
    for (i = 0; i < a->count; i++) {
        struct idax_extent *e = &delta[i];
        struct idax_binding_usage *b;
        ret = -EINVAL;
        if (e->logical != changes[i].logical || e->length != PAGE_SIZE ||
            !PAGE_ALIGNED(e->offset) || e->binding >= IDAX_MAX_BINDINGS)
            goto out;
        updates[i] = kmemdup(e, sizeof(*e), GFP_KERNEL);
        if (!updates[i]) {
            ret = -ENOMEM;
            goto out;
        }
        ret = xa_reserve(&v->ready_pages, e->logical >> PAGE_SHIFT, GFP_KERNEL);
        if (ret)
            goto out;
        mutex_lock(&v->dev->lock);
        ret = idax_view_get(v, e, 1);
        mutex_unlock(&v->dev->lock);
        if (ret)
            goto out;
        held++;
        b = &v->bindings[e->binding];
        ret = -ERANGE;
        if (changes[i].offset != U64_MAX && (b->layer != a->sealed_layer ||
            b->file_offset + e->offset - b->start != changes[i].offset))
            goto out;
    }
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
    fresh->fault_gate = &v->fault_gate;
    fresh->view = v;
    if (v->upper->resident) {
        ret = idax_upper_resident(fresh, v->upper->capacity);
        if (ret) {
            idax_upper_close(fresh);
            goto out;
        }
    }
    /* View replacement is fully reserved. Alias restoration may still fail;
     * state 4 retains the retired upper and keeps the guest paused for retry. */
    mutex_lock(&v->dev->lock);
    for (i = 0; i < a->count; i++) {
        const struct idax_extent *old = idax_lookup(v, delta[i].logical);
        struct idax_extent *replaced;
        idax_view_put(v, old, 1);
        replaced = xa_store(&v->ready_pages, delta[i].logical >> PAGE_SHIFT,
                            updates[i], GFP_NOWAIT); /* xa_reserve above */
        BUG_ON(xa_is_err(replaced));
        kfree(replaced);
        v->bindings[delta[i].binding].source_generation = a->generation;
        updates[i] = NULL;
    }
    held = 0; /* temporary page holds now belong to the live sparse view */
    mutex_lock(&v->upper_lifetime);
    previous = v->upper;
    v->upper = fresh;
    mutex_unlock(&v->upper_lifetime);
    v->generation = a->generation;
    v->checkpoint_state = 4;
    v->retired_upper = previous;
    mutex_unlock(&v->dev->lock);
    ret = restore_aliases(v);
out:
    mutex_lock(&v->dev->lock);
    while (held)
        idax_view_put(v, &delta[--held], 1);
    mutex_unlock(&v->dev->lock);
    if (updates) {
        for (i = 0; i < a->count; i++) {
            if (updates[i]) {
                xa_release(&v->ready_pages, updates[i]->logical >> PAGE_SHIFT);
                kfree(updates[i]);
            }
        }
    }
    kvfree(updates);
    kvfree(changes);
    kvfree(delta);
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
    if (!abort && v->retired_view && v->retired_view->upper->pool_dev && !v->upper->pool_dev)
        return -ENXIO;
    if (abort && v->upper->resident) {
        WRITE_ONCE(v->installer, current);
        ret = idax_restore(v->upper);
        WRITE_ONCE(v->installer, NULL);
        if (ret)
            return ret;
    }
    sb = file_inode(v->checkpoint_mount)->i_sb;
    idax_upper_quiesce(v->upper, false);
    WRITE_ONCE(v->paused, false); /* thaw's metadata writes use the fresh upper */
    ret = thaw_super(sb, FREEZE_HOLDER_USERSPACE, NULL);
    if (ret) {
        WRITE_ONCE(v->paused, true);
        return ret;
    }
    fput(v->checkpoint_mount);
    v->checkpoint_mount = NULL;
    v->checkpoint_state = 0;
    if (abort)
        WRITE_ONCE(v->memory_generation, 0);
    if (v->retired_view)
        queue_work(system_unbound_wq, &v->retire_work);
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
    if (cmd != IDAX_PREPARE && cmd != IDAX_PREPARE_MEMORY && cmd != IDAX_MEMORY_MEMBERS && cmd != IDAX_MEMORY_BLOCKS && cmd != IDAX_PREPARE_RANGES && cmd != IDAX_STAGE && cmd != IDAX_CANCEL_STAGE && cmd != IDAX_CHECKPOINT_STATUS &&
        a.generation != v->checkpoint_generation) {
        ret = -ESTALE;
        goto unlock;
    }
    v->configuring = true;
    mutex_unlock(&d->lock);
    switch (cmd) {
    case IDAX_RECEIPTS: {
        struct idax_change *entries;
        ret = -EINVAL;
        if (v->checkpoint_state != 2 || a.count != v->upper->count)
            break;
        entries = vmemdup_array_user(u64_to_user_ptr(a.entries), a.count, sizeof(*entries));
        if (IS_ERR(entries))
            ret = PTR_ERR(entries);
        else {
            ret = idax_upper_receipts(v->upper, entries, a.count);
            kvfree(entries);
        }
        break;
    }
    case IDAX_STAGE: ret = idax_stage(v, &a); break;
    case IDAX_ACTIVATE: ret = idax_activate(v, &a); break;
    case IDAX_CANCEL_STAGE: idax_cancel_stage(v); ret = 0; break;
    case IDAX_PREPARE:
    case IDAX_PREPARE_RANGES:
    case IDAX_PREPARE_MEMORY:
        if (v->upper && !v->checkpoint_state) v->upper->lazy_handoff = cmd != IDAX_PREPARE;
        ret = prepare(v, &a, cmd == IDAX_PREPARE_MEMORY);
        break;
    case IDAX_DURABLE_ACK:
        ret = v->checkpoint_state ? -EBUSY : 0;
        if (!ret)
            WRITE_ONCE(v->memory_generation, 0);
        break;
    case IDAX_DETACH:
        if (v->checkpoint_state == 1) {
            idax_upper_detach(v->upper);
            v->checkpoint_state = 2;
        }
        ret = v->checkpoint_state == 2 ? 0 : -EINVAL;
        break;
    case IDAX_DUMP: ret = dump(v, &a, false, false); break;
    case IDAX_DUMP_MEMORY: ret = dump(v, &a, true, false); break;
    case IDAX_MEMORY_MEMBERS: ret = dump(v, &a, true, true); break;
    case IDAX_MEMORY_BLOCKS: ret = memory_blocks(v, &a, true); break;
    case IDAX_FROZEN_BLOCKS: ret = memory_blocks(v, &a, false); break;
    case IDAX_INSTALL: ret = install(v, &a); break;
    case IDAX_FINISH: ret = resume(v, false); break;
    case IDAX_ABORT: ret = resume(v, true); break;
    case IDAX_CHECKPOINT_STATUS: ret = 0; break;
    }
    mutex_lock(&d->lock);
    v->configuring = false;
    a.state = v->checkpoint_state;
    a.generation = v->checkpoint_generation;
    if (cmd != IDAX_MEMORY_BLOCKS && cmd != IDAX_FROZEN_BLOCKS)
        a.scanned_inodes = cmd == IDAX_STAGE || cmd == IDAX_ACTIVATE ? v->staged_revision : v->scanned_inodes;
    if (cmd != IDAX_DUMP && cmd != IDAX_DUMP_MEMORY && cmd != IDAX_MEMORY_MEMBERS && cmd != IDAX_MEMORY_BLOCKS && cmd != IDAX_FROZEN_BLOCKS && v->upper)
        a.count = v->upper->count;
unlock:
    mutex_unlock(&d->lock);
    if (!ret && copy_to_user(arg, &a, sizeof(a)))
        ret = -EFAULT; /* retried transaction queries state; never rolls back */
    return ret;
}
