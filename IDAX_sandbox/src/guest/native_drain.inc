/* Frozen, generation-checked retirement. Only native XArray values whose
 * binding is absent from the committed root are evicted. Ordinary folios and
 * MAP_PRIVATE anonymous COW pages are never removed. */
static bool drain_binding_retired(struct native_binding *b, const u64 *active)
{
    return b && (b->extent.binding >= 1024 ||
        active[b->extent.binding] != b->extent.generation);
}

static bool drain_catalog_retired(struct catalog_inode *ci, const u64 *active)
{
    unsigned int n;
    for (n = 0; n < ci->count; n++)
        if (drain_binding_retired(ci->seeded ? ci->state.seeds[n]->binding :
                                  ci->extents[n].binding, active)) return true;
    return false;
}

static bool drain_mapping_locked(struct address_space *mapping)
{
    struct vm_area_struct *vma;
    bool locked = false;
    i_mmap_lock_read(mapping);
    vma_interval_tree_foreach(vma, &mapping->i_mmap, 0, ULONG_MAX) {
        if (READ_ONCE(vma->vm_flags) & VM_LOCKED) { locked = true; break; }
    }
    i_mmap_unlock_read(mapping);
    return locked;
}

static int block_drain_retired(struct native_catalog *c,
        struct idax_block_request *request, u64 values[8])
{
    u64 *active, epoch, started = ktime_get_ns();
    unsigned long ino = request->entry;
    unsigned int kind, slot, visited;
    int ret = 0;

    if (request->count != 8) return -EINVAL;
    active = kvcalloc(1024, sizeof(*active), GFP_KERNEL);
    if (!active) return -ENOMEM;
    memset(values, 0, sizeof(u64) * 8);
    mutex_lock(&c->lock);
    if (!c->block || c->pending_block || c->block->generation != request->generation) {
        mutex_unlock(&c->lock); ret = -ESTALE; goto out;
    }
    epoch = c->epoch;
    for (kind = 0; kind < 2; kind++) for (slot = 0; slot < 256; slot++) {
        struct native_binding *b = c->block->sources[kind][slot].binding;
        if (b && b->extent.binding < 1024) active[b->extent.binding] = b->extent.generation;
    }
    mutex_unlock(&c->lock);
    for (visited = 0; visited < 1024 && ino != ULONG_MAX; visited++, ino++) {
        struct catalog_inode *ci;
        struct inode *inode = NULL;
        struct address_space *mapping;
        unsigned long index = 0;
        void *value;

        mutex_lock(&c->lock);
        if (c->epoch != epoch) { mutex_unlock(&c->lock); ret = -ESTALE; break; }
        rcu_read_lock();
        xa_lock_irq(&c->inodes);
        ci = xa_find(&c->inodes, &ino, ULONG_MAX, XA_PRESENT);
        if (ci && ci->mapping) inode = ci->mapping->host;
        xa_unlock_irq(&c->inodes);
        if (inode) inode = igrab(inode);
        rcu_read_unlock();
        if (!ci) { mutex_unlock(&c->lock); ino = ULONG_MAX; break; }
        values[0]++;
        if (!inode) {
            bool remove = false;
            if (!ci->dirty && drain_catalog_retired(ci, active)) {
                xa_lock_irq(&c->inodes);
                remove = !ci->mapping;
                if (remove) __xa_erase(&c->inodes, ino);
                xa_unlock_irq(&c->inodes);
            }
            if (remove) {
                c->bytes -= catalog_inode_bytes(ci);catalog_inode_free(ci);values[4]++;
            }
            mutex_unlock(&c->lock);
            continue;
        }
        mutex_unlock(&c->lock);
        mapping = inode->i_mapping;
        filemap_invalidate_lock(mapping);
        mutex_lock(&c->lock);
        ci = xa_load(&c->inodes, ino);
        if (c->epoch != epoch) { ret = -ESTALE; goto unlock; }
        if (!ci || ci->generation != inode->i_generation) goto unlock;
        if (ci->dirty || mapping_tagged(mapping, PAGECACHE_TAG_DIRTY) ||
            mapping_tagged(mapping, PAGECACHE_TAG_WRITEBACK)) { values[3]++; goto unlock; }
        if (drain_mapping_locked(mapping)) {
            values[2] += READ_ONCE(mapping->nr_shared);values[7]++;goto unlock;
        }
        while ((value = xa_find(&mapping->i_pages, &index, ULONG_MAX, XA_PRESENT))) {
            struct native_entry *e;
            unsigned long count;
            u64 offset;
            if (!xa_is_value(value)) goto next;
            e = entry_get(mapping, index);
            if (!e) goto next;
            mutex_lock(&e->lock);
            count = 1UL << e->order;
            index = e->index + count - 1;
            if (!drain_binding_retired(e->source->binding, active)) goto put_entry;
            if (mapping_mapped(mapping))
                unmap_mapping_pages(mapping, e->index, count, false);
            /* PTE refs are gone after the TLB flush. GUP pins and outstanding
             * aliases remain conservatively busy and retain the old binding. */
            offset = ((u64)e->pfn << PAGE_SHIFT) - e->source->dev->physical;
            if (!e->source->pages_held || idax_pages_busy(e->source->dev, offset, count << PAGE_SHIFT)) {
                values[2] += count; goto put_entry;
            }
            xa_lock_irq(&mapping->i_pages);
            value = __xa_cmpxchg(&mapping->i_pages, e->index, entry_value(e), NULL, GFP_NOWAIT);
            if (value == entry_value(e)) {
                idax_cache_erase(mapping, value);
                values[1] += count;
            }
            xa_unlock_irq(&mapping->i_pages);
put_entry:
            mutex_unlock(&e->lock);
            entry_put(e);
next:
            if (index++ == ULONG_MAX) break;
            cond_resched();
        }
        if (drain_catalog_retired(ci, active)) {
            struct catalog_inode *fresh = kzalloc(sizeof(*fresh), GFP_NOFS);
            if (!fresh) { ret = -ENOMEM; goto unlock; }
            fresh->generation = ci->generation;
            xa_lock_irq(&c->inodes);
            fresh->mapping = ci->mapping;fresh->accessed = ci->accessed;
            __xa_store(&c->inodes, ino, fresh, GFP_NOWAIT);
            xa_unlock_irq(&c->inodes);
            c->bytes -= catalog_inode_bytes(ci);c->bytes += sizeof(*fresh);
            catalog_inode_free(ci);values[4]++;
            WRITE_ONCE(mapping->idax_catalog_epoch, 0);
        }
unlock:
        mutex_unlock(&c->lock);
        filemap_invalidate_unlock(mapping);
        iput(inode);
        if (ret) break;
        cond_resched();
    }
    values[5] = ino;
    /* Never hold inode/catalog locks while completing source/window unmaps.
     * Delayed pinned sources remain queued and keep their VMM references. */
    if (c->dev->native_retire_queue) flush_workqueue(c->dev->native_retire_queue);
out:
    values[6] = ktime_get_ns() - started;
    kvfree(active);
    return ret;
}
