// SPDX-License-Identifier: GPL-2.0-only
/* Only the metadata lookup may look ahead. Neither the caller's activation
 * interval nor the number of bytes copied changes. If the larger lookup
 * fails, resolve just the original request and propagate its actual result. */
static int standard_resolve(struct kiocb *iocb, struct iov_iter *to,
                            struct native_catalog *c, loff_t size, pgoff_t end)
{
    struct address_space *mapping = iocb->ki_filp->f_mapping;
    pgoff_t index = iocb->ki_pos >> PAGE_SHIFT;
    u64 state = READ_ONCE(iocb->ki_filp->f_ra.idax_stream);

    if (state && standard_enabled(STANDARD_READ)) {
        struct standard_step step = standard_next(state, READ_ONCE(c->epoch),
                                                   index, 1, false);
        pgoff_t limit = min_t(pgoff_t, size >> PAGE_SHIFT, end + step.request);

        if (limit > end + 1 && PAGE_ALIGNED(iocb->ki_pos) &&
            iov_iter_count(to) == PAGE_SIZE &&
            !block_resolve(mapping, index, limit))
            return 0;
    }
    return block_resolve(mapping, index, end);
}

/* The caller holds e, hence its immutable binding and generation, until
 * completion. Under the catalog and i_pages locks, intersect the current
 * resolved extent with the installed entries. An absent page is permissible
 * only inside a freshly resolved clean extent with matching physical offset.
 * A writer can replace a page after this check. The advice still names the
 * pinned immutable bytes and cannot install a guest mapping or return data. */
static pgoff_t standard_limit(struct address_space *mapping, struct native_catalog *c,
                              struct native_entry *e, u64 epoch, pgoff_t index,
                              pgoff_t limit)
{
    struct native_source *s = e->source;
    struct native_binding *b = s->binding;
    struct inode *inode = mapping->host;
    struct catalog_inode *ci;
    pgoff_t pos = index, resolved = index;
    u64 logical = (u64)index << PAGE_SHIFT;
    u64 offset = ((u64)entry_pfn(e, index) << PAGE_SHIFT) - s->dev->physical;
    unsigned int n;

    if (!b || s->window_token || b->extent.binding != s->extent.binding ||
        b->extent.generation != s->extent.generation || offset < b->base ||
        offset - b->base >= b->length || !mutex_trylock(&c->lock))
        return pos;
    ci = xa_load(&c->inodes, inode->i_ino);
    if (epoch != c->epoch || !ci || ci->generation != inode->i_generation)
        goto out;
    limit = min_t(pgoff_t, limit, i_size_read(inode) >> PAGE_SHIFT);
    limit = min_t(pgoff_t, limit, index + ((b->length - (offset - b->base)) >> PAGE_SHIFT));
    if (ci->dirty && catalog_dirty_last(ci) > logical)
        limit = min_t(pgoff_t, limit, catalog_dirty_first(ci) >> PAGE_SHIFT);
    if (index >= limit)
        goto out;
    if (ci->resolved_epoch == epoch) {
        for (n = 0; n < ci->count; n++) {
            struct catalog_extent *run = &ci->extents[n];

            if (run->logical > logical)
                break;
            if (run->binding == b && logical - run->logical < run->length &&
                run->offset + (logical - run->logical) == offset) {
                resolved = min_t(pgoff_t, limit, (run->logical + run->length) >> PAGE_SHIFT);
                break;
            }
        }
    }
    xa_lock_irq(&mapping->i_pages);
    if (xa_load(&mapping->i_pages, index) == entry_value(e)) {
        while (pos < limit) {
            unsigned long found = pos;
            void *value = xa_find(&mapping->i_pages, &found, limit - 1, XA_PRESENT);
            struct native_entry *part;

            if (!value || found > pos) {
                pos = max(pos, min(resolved, value ? found : limit));
                if (!value || pos != found)
                    break;
            }
            if (!xa_is_value(value))
                break;
            part = value_entry(value);
            if (part->source->binding != b || part->source->window_token ||
                entry_pfn(part, pos) != entry_pfn(e, index) + (pos - index))
                break;
            pos = min(limit, part->index + (1UL << part->order));
        }
    }
    xa_unlock_irq(&mapping->i_pages);
out:
    mutex_unlock(&c->lock);
    return pos;
}

/* The old prediction can cover a catalog extent beyond the current
 * request, including a rounded-up EOF block or a later private page.
 * Bound it by the locked entry (or locked fault-around run) first.
 * Contention suppresses advice and does not affect demand or PTEs. */
static unsigned int standard_legacy_pages(struct address_space *mapping,
                                           struct native_entry *e, pgoff_t index,
                                           unsigned int requested, unsigned int available)
{
    struct native_catalog *c = READ_ONCE(mapping->host->i_sb->s_idax_catalog);
    unsigned int pages = min(requested, available);
    pgoff_t end;
    u64 epoch;

    if (!c || pages < 2)
        return 0;
    epoch = READ_ONCE(c->epoch);
    end = standard_limit(mapping, c, e, epoch, index, index + pages);
    return end > index + 1 && epoch == READ_ONCE(c->epoch) ? end - index : 0;
}

/* Claim one stream update. If another reader interleaves, leave growth
 * disabled and discard this prediction. No stream ever pins a source. */
static void standard_advance(struct address_space *mapping, struct native_entry *e,
                             u64 *word, u64 old, pgoff_t index,
                             struct vm_area_struct *vma)
{
    struct native_catalog *c = READ_ONCE(mapping->host->i_sb->s_idax_catalog);
    unsigned int stride = vma ? 16 - (index & 15) : 1;
    pgoff_t first = index + !vma;
    struct standard_step step;
    unsigned int pages = 0;
    u64 epoch, next;

    if (!c || e->source->window_token) {
        WRITE_ONCE(*word, 0);
        return;
    }
    epoch = READ_ONCE(c->epoch);
    step = standard_next(old, epoch, index, stride, !!vma);
    if (step.request >= 2) {
        pgoff_t end = first + step.request;

        if (vma)
            end = min(end, vma->vm_pgoff + ((vma->vm_end - vma->vm_start) >> PAGE_SHIFT));
        end = standard_limit(mapping, c, e, epoch, index, end);
        if (end > first + 1)
            pages = end - first;
    }
    next = standard_commit(step, epoch, index + stride, vma ? stride : 0, pages);
    if (cmpxchg(word, old, next) != old) {
        WRITE_ONCE(*word, 0);
        return;
    }
    /* Keep the same stream progression for filemap fault-around. Only
     * send op 6 for a shared read-only data mapping. MAP_SHARED on an
     * O_RDONLY file retains VM_MAYSHARE even when VM_SHARED is cleared. */
    if (vma && (vma->vm_flags & (VM_READ | VM_MAYSHARE | VM_WRITE | VM_EXEC)) !=
               (VM_READ | VM_MAYSHARE))
        return;
    if (pages && epoch == READ_ONCE(c->epoch)) {
        u64 offset = ((u64)entry_pfn(e, index) << PAGE_SHIFT) - e->source->dev->physical;

        entry_predict(e->source, offset + (vma ? 0 : PAGE_SIZE), pages,
                      vma ? STANDARD_HINT_MMAP : STANDARD_HINT_READ);
    }
}
