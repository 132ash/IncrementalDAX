/* Frozen range transactions. Publication owns source references; each batch
 * takes temporary inode references under RCU and releases them before return. */
static struct inode *catalog_live_inode(struct native_catalog *c,
        unsigned long *ino, xa_mark_t mark)
{
    struct catalog_inode *ci;
    struct inode *inode;
    unsigned long flags;

    for (;;) {
        rcu_read_lock();
        xa_lock_irqsave(&c->inodes, flags);
        ci = xa_find(&c->inodes, ino, ULONG_MAX, mark);
        inode = ci && ci->mapping ? ci->mapping->host : NULL;
        xa_unlock_irqrestore(&c->inodes, flags);
        if (inode) inode = igrab(inode);
        rcu_read_unlock();
        if (inode || !ci || *ino == ULONG_MAX) return inode;
        (*ino)++;
    }
}

#include "native_candidates.inc"

long idax_native_catalog_ranges_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_catalog_ranges a;
    struct idax_catalog_range *rows;
    struct idax_extent scratch[16];
    struct native_catalog *c;
    struct file *file;
    unsigned int count = 0, capacity;
    int ret = 0;

    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (!a.count || a.count > 4096 || (a.mode != 1 && a.mode != 2)) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    c = file_inode(file)->i_sb->s_idax_catalog;
    if (!c || c->dev != d) { ret = -ENODEV; goto put; }
    if (READ_ONCE(file_inode(file)->i_sb->s_writers.frozen) != SB_FREEZE_COMPLETE) {
        ret = -EBUSY; goto put;
    }
    if (a.epoch && a.epoch != READ_ONCE(c->epoch)) { ret = -ESTALE; goto put; }
    a.epoch = READ_ONCE(c->epoch);
    capacity = a.count;
    rows = kvmalloc_array(capacity, sizeof(*rows), GFP_KERNEL);
    if (!rows) { ret = -ENOMEM; goto put; }
    a.visited = 0;
    if (a.mode == 1 && c->block && READ_ONCE(handoff_mode)) {
        ret = handoff_ranges(c, &a, rows, &count, capacity);
        goto collected;
    }
    while (count < capacity && a.ino != U64_MAX && a.visited < 1024) {
        unsigned long ino = a.ino;
        struct inode *inode = catalog_live_inode(c, &ino,
            a.mode == 1 ? CATALOG_RESIDENT : CATALOG_ACCESSED);
        struct catalog_inode *ci;
        unsigned int n, j, found, requested;
        u64 next, size;

        if (!inode) { a.ino = U64_MAX; break; }
        if (ino != a.ino) a.page = 0;
        a.ino = ino;
        a.visited++;
        if (a.mode == 1 && c->block) handoff_visit(ino);
        size = i_size_read(inode);
        next = a.page;
        requested = min_t(unsigned int, ARRAY_SIZE(scratch), capacity - count);
        if (a.mode == 1 && c->block) requested = 1;
        found = native_dump_mapping(d, inode->i_mapping, scratch, requested, &next, a.mode,
            a.mode == 1 && c->block ? SZ_64M : 0);
        for (n = 0; n < found && count < capacity; n++) {
                struct idax_extent *e = &scratch[n];
                if (a.mode == 1 && c->block) {
                    handoff_candidates(ino, e->length >> PAGE_SHIFT);
                    ret = block_resolve(inode->i_mapping, e->logical >> PAGE_SHIFT,
                        (e->logical + e->length) >> PAGE_SHIFT);
                    if (ret) break;
                }
                mutex_lock(&c->lock);
                ci = xa_load(&c->inodes, ino);
                if (!ci || ci->generation != inode->i_generation) {
                    mutex_unlock(&c->lock); continue;
                }
                if (a.mode == 2) {
                    rows[count++] = (struct idax_catalog_range){ino, inode->i_generation, size, *e};
                    a.page = (e->logical + e->length) >> PAGE_SHIFT;
                    mutex_unlock(&c->lock);
                    continue;
                }
                for (j = 0; j < ci->count && count < capacity; j++) {
                    struct catalog_extent *s = &ci->extents[j];
                    u64 begin = max3(e->logical, s->logical, a.page << PAGE_SHIFT);
                    u64 end = min3(e->logical + e->length, s->logical + s->length,
                                   size & PAGE_MASK);
                    if (begin >= end) continue;
                    rows[count++] = (struct idax_catalog_range){ino, inode->i_generation, size,
                        {begin, s->offset + begin - s->logical, end - begin,
                         s->binding->extent.binding, s->binding->extent.generation}};
                    a.page = end >> PAGE_SHIFT;
                }
                mutex_unlock(&c->lock);
        }
        iput(inode);
        if (ret) break;
        if (count == capacity) break;
        if (found < requested) {
            a.ino = ino == ULONG_MAX ? U64_MAX : ino + 1;
            a.page = 0;
        } else a.page = next;
    }
collected:
    a.count = count;
    xa_lock_irq(&c->inodes);
    c->range_batches++;
    xa_unlock_irq(&c->inodes);
    if (copy_to_user(u64_to_user_ptr(a.rows), rows, count * sizeof(*rows)) ||
        copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
    kvfree(rows);
put:
    fput(file);
    return ret;
}

long idax_native_catalog_handoff_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_catalog_request a;
    struct discard_batch storage, *batch;
    struct native_catalog *c;
    struct file *file;
    unsigned int n, extents_total = 0;
    int ret = 0;

    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (!a.count || a.count > 256) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    c = file_inode(file)->i_sb->s_idax_catalog;
    if (!c || c->dev != d) { ret = -ENODEV; goto out; }
    if (READ_ONCE(file_inode(file)->i_sb->s_writers.frozen) != SB_FREEZE_COMPLETE) {
        ret = -EBUSY; goto out;
    }
    if (a.flags != READ_ONCE(c->epoch)) { ret = -ESTALE; goto out; }
    a.cursor = 0;
    if (indexed_handoff()) lru_add_drain_all();
    batch = discard_begin(&storage, c, a.flags);
    for (n = 0; n < a.count; n++) {
        struct idax_catalog_record row;
        struct idax_native_install install = {.reserved = IDAX_NATIVE_HANDOFF};
        struct idax_extent *extents;
        struct inode *inode;
        unsigned long ino;

        if (copy_from_user(&row, u64_to_user_ptr(a.rows) + n * sizeof(row), sizeof(row))) {
            ret = -EFAULT; break;
        }
        if (!row.count || row.count > 4096 - extents_total) { ret = -EINVAL; break; }
        extents_total += row.count;
        ino = row.ino;
        inode = READ_ONCE(handoff_mode) && c->block ? handoff_inode(c, ino) :
            catalog_live_inode(c, &ino, CATALOG_RESIDENT);
        if (!inode) continue;
        if (ino != row.ino || inode->i_generation != row.generation || i_size_read(inode) != row.size) {
            iput(inode); continue;
        }
        extents = vmemdup_array_user(u64_to_user_ptr(row.extents), row.count, sizeof(*extents));
        if (IS_ERR(extents)) ret = PTR_ERR(extents);
        else {
            install.count = row.count;
            if (READ_ONCE(handoff_mode) && c->block &&
                !handoff_validate(c, inode, a.flags, extents, row.count))
                ret = -ESTALE;
            else ret = native_install_mapping(d, inode, &install, extents, batch);
            a.cursor += install.installed;
            kvfree(extents);
        }
        iput(inode);
        if (ret) break;
    }
    discard_end(batch);
    if (!ret && copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
out:
    fput(file);
    return ret;
}
