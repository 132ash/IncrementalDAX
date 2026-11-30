/* Mount-scoped immutable catalog. Entries own source references, never inodes.
 * Filesystem freeze serializes publication. Runtime lock order is invalidate
 * lock -> catalog lock -> i_pages. Dirty ranges survive writeback and reclaim. */
struct catalog_inode {
    u64 generation, size, first, last;
    bool dirty, accessed;
    unsigned int count;
    struct native_source **sources;
};
struct native_catalog {
    struct mutex lock;
    struct xarray inodes, bindings;
    struct idax_device *dev;
    u64 epoch, bytes, installs, installed_pages, dirty_events;
};

static void catalog_inode_free(struct catalog_inode *ci)
{
    unsigned int n;
    if (!ci) return;
    for (n = 0; n < ci->count; n++) source_put(ci->sources[n]);
    kvfree(ci->sources);
    kfree(ci);
}

void idax_catalog_destroy(struct super_block *sb)
{
    struct native_catalog *c = sb->s_idax_catalog;
    struct catalog_inode *ci;
    unsigned long ino;
    if (!c) return;
    sb->s_idax_catalog = NULL;
    xa_for_each(&c->inodes, ino, ci) catalog_inode_free(ci);
    xa_destroy(&c->inodes);
    mutex_lock(&c->dev->lock);
    {
        struct native_binding *binding;
        xa_for_each(&c->bindings, ino, binding) binding->registry = NULL;
    }
    mutex_unlock(&c->dev->lock);
    xa_destroy(&c->bindings);
    kfree(c);
}

void idax_catalog_forget(struct inode *inode)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct catalog_inode *ci;
    if (!c) return;
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (ci && ci->generation == inode->i_generation) {
        ci->dirty = true; ci->first = 0; ci->last = LLONG_MAX;
    }
    mutex_unlock(&c->lock);
}

int idax_catalog_dirty(struct inode *inode, loff_t start, loff_t end)
{
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct catalog_inode *ci;
    int ret = 0;
    if (!c || !S_ISREG(inode->i_mode) || end <= start) return 0;
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (!ci || ci->generation != inode->i_generation) {
        struct catalog_inode *fresh = kzalloc(sizeof(*fresh), GFP_NOFS);
        if (!fresh) { ret = -ENOMEM; goto out; }
        fresh->generation = inode->i_generation;
        ret = xa_err(xa_store(&c->inodes, inode->i_ino, fresh, GFP_NOFS));
        if (ret) { kfree(fresh); goto out; }
        if (ci) c->bytes -= sizeof(*ci) + ci->count * sizeof(void *);
        catalog_inode_free(ci);
        c->bytes += sizeof(*fresh);
        ci = fresh;
    }
    if (!ci->dirty) { ci->first = start; ci->last = end; }
    else { ci->first = min_t(u64, ci->first, start); ci->last = max_t(u64, ci->last, end); }
    ci->dirty = ci->accessed = true;
    c->dirty_events++;
    WRITE_ONCE(inode->i_mapping->idax_catalog_epoch, 0);
out:
    mutex_unlock(&c->lock);
    return ret;
}

/* Install only the requested logical window. Registration runs before inode,
 * mapping and catalog locks; the immutable plan is revalidated at publication. */
static bool catalog_range_present(struct address_space *mapping, pgoff_t first,
                                  pgoff_t last)
{
    bool present = true;
    xa_lock_irq(&mapping->i_pages);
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

int idax_catalog_activate(struct address_space *mapping, pgoff_t first,
                          pgoff_t last)
{
    struct inode *inode = mapping->host;
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct catalog_inode *ci;
    struct native_source **plans = NULL;
    u64 epoch, sequence, dirty_first = 0, dirty_last = 0, installed = 0;
    unsigned int n, count = 0, nofs, retries = 0;
    bool dirty = false;
    int ret = 0;
    if (!c) return 0;
    last = min_t(pgoff_t, last, i_size_read(inode) >> PAGE_SHIFT);
    if (mapping_idax_native(mapping) && (first >= last ||
        catalog_range_present(mapping, first, last))) return 0;
retry:
    nofs = memalloc_nofs_save();
    filemap_invalidate_lock(mapping);
    catalog_mark_native(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (first >= last || !ci || ci->generation != inode->i_generation) goto unlock;
    ci->accessed = true;
    epoch = c->epoch;
    dirty = ci->dirty; dirty_first = ci->first; dirty_last = ci->last;
    xa_lock_irq(&mapping->i_pages);
    sequence = mapping->idax_catalog_seq;
    xa_unlock_irq(&mapping->i_pages);
    plans = kvcalloc(ci->count, sizeof(*plans), GFP_NOFS);
    if (ci->count && !plans) { ret = -ENOMEM; goto unlock; }
    for (n = 0; n < ci->count; n++) {
        struct native_source *s = ci->sources[n], *p;
        u64 begin = max_t(u64, (u64)first << PAGE_SHIFT, s->extent.logical);
        u64 end = min_t(u64, (u64)last << PAGE_SHIFT, s->extent.logical + s->extent.length);
        if (begin >= end || (dirty && begin >= dirty_first && end <= dirty_last)) continue;
        if (catalog_range_present(mapping, begin >> PAGE_SHIFT, end >> PAGE_SHIFT)) continue;
        p = kzalloc(sizeof(*p), GFP_NOFS);
        if (!p) { ret = -ENOMEM; break; }
        p->dev = s->dev; p->binding = s->binding;
        refcount_inc(&p->binding->refs);
        p->extent = s->extent;
        p->extent.logical = begin;
        p->extent.offset += begin - s->extent.logical;
        p->extent.length = end - begin;
        p->predict_end = s->extent.logical + s->extent.length;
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
        ret = idax_get_pages(p->dev, p->extent.offset, p->extent.length);
        if (ret) goto release;
        p->pages_held = true;
    }
    nofs = memalloc_nofs_save();
    filemap_invalidate_lock(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    xa_lock_irq(&mapping->i_pages);
    if (c->epoch != epoch || sequence != mapping->idax_catalog_seq || !ci ||
        ci->generation != inode->i_generation || ci->dirty != dirty ||
        ci->first != dirty_first || ci->last != dirty_last) ret = -EAGAIN;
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
            void *value;
            if (ci->dirty) {
                pgoff_t begin = ci->first >> PAGE_SHIFT;
                pgoff_t end = ci->last == LLONG_MAX ? ULONG_MAX : DIV_ROUND_UP(ci->last, PAGE_SIZE);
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
            if (ret) goto unlock;
            pos = stop;
        }
    }
    WRITE_ONCE(mapping->idax_catalog_epoch, c->epoch);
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
    return ret;
}

/* A speculative activation window is prepared only when its immediate
 * fault-around window has a gap; a sliding lookahead must not reinstall its
 * tail at every fault. Reads continue checking their complete known request. */
int idax_catalog_fault(struct address_space *mapping, pgoff_t first, pgoff_t last)
{
    if (mapping_idax_native(mapping) &&
        catalog_range_present(mapping, first, min_t(pgoff_t, first + 16, last))) return 0;
    return idax_catalog_activate(mapping, first, last);
}

/* One device reference and MMIO validation per immutable binding, shared by
 * every catalog extent. Device-page references still track each live extent. */
static struct native_source *catalog_source(struct native_catalog *c, struct idax_extent *e, bool active)
{
    struct idax_device *d = c->dev;
    struct native_binding *b = xa_load(&c->bindings, e->binding), *old;
    struct native_source *s;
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
        ret = idax_binding_ref(d, e, true);
        if (ret) { kfree(b); return ERR_PTR(ret); }
        old = xa_store(&c->bindings, e->binding, b, GFP_KERNEL);
        if (xa_is_err(old)) { ret = xa_err(old); native_binding_put(b); return ERR_PTR(ret); }
        if (old) old->registry = NULL;
        b->registry = &c->bindings;
    } else refcount_inc(&b->refs);
    if (e->offset < b->base || e->offset - b->base >= b->length ||
        e->length > b->length - (e->offset - b->base)) { native_binding_put(b); return ERR_PTR(-EINVAL); }
    s = kzalloc(sizeof(*s), GFP_KERNEL);
    if (!s) { native_binding_put(b); return ERR_PTR(-ENOMEM); }
    s->dev = d; s->extent = *e; s->binding = b;
    refcount_set(&s->refs, 1);
    INIT_DELAYED_WORK(&s->release, native_source_release);
    ret = active ? idax_get_pages(d, e->offset, e->length) : 0;
    if (ret) { native_binding_put(b); kfree(s); return ERR_PTR(ret); }
    s->pages_held = active;
    atomic64_add(ksize(s), &source_bytes);
    return s;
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
    if (a.flags > 1 || a.count > 8192) return -EINVAL;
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
            mutex_init(&c->lock); xa_init(&c->inodes); xa_init(&c->bindings); c->dev = d; c->epoch = 1;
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
            ci = kzalloc(sizeof(*ci), GFP_KERNEL);
            if (!ci) { ret = -ENOMEM; break; }
            ci->generation = r.generation; ci->size = r.size;
            ci->sources = kvcalloc(r.count, sizeof(*ci->sources), GFP_KERNEL);
            if (r.count && !ci->sources) { kfree(ci); ret = -ENOMEM; break; }
            extents = vmemdup_array_user(u64_to_user_ptr(r.extents), r.count, sizeof(*extents));
            if (IS_ERR(extents)) { catalog_inode_free(ci); ret = PTR_ERR(extents); break; }
            mutex_lock(&d->lock);
            for (j = 0; j < r.count; j++) {
                struct native_source *s;
                struct idax_extent *e = &extents[j];
                if (e->logical > r.size || e->length > r.size - e->logical ||
                    (j && e->logical < extents[j-1].logical + extents[j-1].length)) { ret = -EINVAL; break; }
                s = catalog_source(c, e, r.ino == 0);
                if (IS_ERR(s)) { ret = PTR_ERR(s); break; }
                ci->sources[ci->count++] = s;
            }
            mutex_unlock(&d->lock);
            kvfree(extents);
            if (ret) { catalog_inode_free(ci); break; }
            mutex_lock(&c->lock);
            old = xa_store(&c->inodes, r.ino, ci, GFP_NOFS);
            if (xa_is_err(old)) { ret = xa_err(old); mutex_unlock(&c->lock); catalog_inode_free(ci); break; }
            if (old) { ci->accessed = old->accessed; c->bytes -= sizeof(*old) + old->count * sizeof(void *); }
            c->bytes += sizeof(*ci) + ci->count * sizeof(void *);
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
        if (!c) { ret = -ENOENT; goto put; }
        rows = kvmalloc_array(a.count, sizeof(*rows), GFP_KERNEL);
        if (!rows) { ret = -ENOMEM; goto put; }
        mutex_lock(&c->lock);
        xa_for_each_start(&c->inodes, ino, ci, ino) {
            struct idax_catalog_change r;
            if (!(a.flags ? ci->accessed : ci->dirty)) continue;
            if (count == a.count) break;
            r = (struct idax_catalog_change){ .ino=ino, .generation=ci->generation, .first=ci->first, .last=ci->last };
            rows[count++] = r;
        }
        a.cursor = ino; a.count = count;
        mutex_unlock(&c->lock);
        if (copy_to_user(u64_to_user_ptr(a.rows), rows, count * sizeof(*rows))) ret = -EFAULT;
        kvfree(rows);
    } else if (cmd == IDAX_NATIVE_CATALOG_STATE) {
        u64 values[8];
        struct native_binding *binding;
        unsigned long index;
        u64 count = 0;
        if (!c || a.count != ARRAY_SIZE(values)) { ret = -EINVAL; goto put; }
        mutex_lock(&c->lock);
        values[0] = c->bytes;
        values[1] = native_xarray_bytes(rcu_dereference_raw(c->inodes.xa_head));
        values[3] = c->installs; values[4] = c->installed_pages; values[5] = c->dirty_events;
        mutex_unlock(&c->lock);
        mutex_lock(&d->lock);
        xa_for_each(&c->bindings, index, binding) count++;
        mutex_unlock(&d->lock);
        values[2] = count; values[6] = atomic64_read(&source_bytes); values[7] = atomic64_read(&entry_bytes);
        if (copy_to_user(u64_to_user_ptr(a.rows), values, sizeof(values))) ret = -EFAULT;
    } else { ret = -EINVAL; }
    if (!ret && copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
put:
    memalloc_nofs_restore(nofs);
    fput(file);
    return ret;
}
