/* Called before generic buffered reads. Private pages, dirty coverage, holes
 * and fragmented requests retain the normal filemap path. An explicitly
 * covered EOF fragment can be copied without installing a shared tail page. */
ssize_t idax_catalog_read(struct kiocb *iocb, struct iov_iter *to)
{
    struct inode *inode = file_inode(iocb->ki_filp);
    struct address_space *mapping = inode->i_mapping;
    struct native_catalog *c = READ_ONCE(inode->i_sb->s_idax_catalog);
    struct catalog_inode *ci;
    struct native_binding *b = NULL;
    loff_t position = iocb->ki_pos, size = i_size_read(inode);
    size_t count, done = 0;
    u64 offset = 0, cached;
    ssize_t ret = -EOPNOTSUPP;
    unsigned int n;
    /* No source bytes are requested. Preserve generic EOF/atime handling
     * without activating the partial final page after a short source read. */
    if (!iov_iter_count(to) || position >= size) return -ENODATA;
    if (c && READ_ONCE(c->block) && position >= 0 &&
        !(iocb->ki_flags & (IOCB_DIRECT | IOCB_NOWAIT | IOCB_NOIO))) {
        ret = block_resolve(mapping, position >> PAGE_SHIFT,
            DIV_ROUND_UP_ULL(min_t(u64, size, position + iov_iter_count(to)), PAGE_SIZE));
        if (ret) return ret;
        ret = -EOPNOTSUPP;
    }
    if (c && catalog_absent(c, mapping)) return -ENODATA;
    /* The activation path already proved this prefix resident in this epoch.
     * Actual filemap reads still pin and revalidate every entry. Reuse the
     * proof before attempting a short source read or repeating activation. */
    if (c && position >= 0 && position < size && iov_iter_count(to) &&
        mapping_idax_native(mapping)) {
        cached = READ_ONCE(mapping->idax_catalog_epoch);
        count = min_t(u64, iov_iter_count(to), size - position);
        if ((cached & CATALOG_PRESENT_PREFIX) &&
            ((cached & CATALOG_CACHE_EPOCH) >> 32) == READ_ONCE(c->epoch) &&
            position + count <= (cached & U32_MAX) << PAGE_SHIFT)
            return -ENODATA;
    }
    if (!short_read || !c || size >= (512 << 10) || (!tail_read && (size & (PAGE_SIZE - 1))) ||
        position < 0 || position >= size ||
        (iocb->ki_flags & (IOCB_DIRECT | IOCB_NOWAIT | IOCB_NOIO)) || !iov_iter_count(to) ||
        (READ_ONCE(mapping->nrpages) || READ_ONCE(mapping->nr_shared))) return ret;
    count = min_t(u64, iov_iter_count(to), size - position);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (!ci || ci->generation != inode->i_generation) {
        catalog_remember_absent(c, mapping);
        ret = -ENODATA; goto unlock;
    }
    if (!ci->count) {
        ret = -ENODATA; goto unlock;
    }
    /* Cover the complete small file so a later read does not install a prefix
     * already copied through this interface. */
    if (ci->count != 1 || ci->extents[0].logical || ci->extents[0].length < size)
        goto unlock;
    if (ci->dirty && position < catalog_dirty_last(ci) &&
        position + count > catalog_dirty_first(ci)) {
        if (position >= catalog_dirty_first(ci) && position + count <= catalog_dirty_last(ci))
            ret = -ENODATA;
        goto unlock;
    }
    for (n = 0; n < ci->count; n++) {
        struct catalog_extent *e = &ci->extents[n];
        if (position < e->logical || position - e->logical >= e->length ||
            count > e->length - (position - e->logical)) continue;
        b = e->binding;
        refcount_inc(&b->refs);
        offset = e->offset + position - e->logical;
        break;
    }
unlock:
    mutex_unlock(&c->lock);
    if (!b) return ret;
    atomic64_inc(&short_read_stats[SR_CALLS]);
    ret = 0;
    while (done < count) {
        size_t part = min_t(size_t, count - done, SZ_2M - (offset & (SZ_2M - 1)));
        bool prepare;
        struct native_read_window *w = read_window_get(b, offset, part, &prepare);
        size_t copied;
        if (IS_ERR(w)) { ret = -EOPNOTSUPP; break; }
        if (prepare) native_read_prepare(b, offset, part);
        /* copy_to_iter may fault into the same filesystem. No mapping,
         * catalog, device or read-cache lock is held across user access. */
        copied = copy_to_iter((void __force *)w->address + (offset & (SZ_2M - 1)), part, to);
        if (copied && trace_idax_native_access_enabled())
            trace_idax_native_access(3, b->extent.binding, b->extent.generation,
                round_down(offset, PAGE_SIZE),
                round_up(offset + copied, PAGE_SIZE) - round_down(offset, PAGE_SIZE));
        read_window_put(b, w);
        offset += copied;
        done += copied;
        if (copied != part) { ret = -EFAULT; break; }
    }
    native_binding_put_catalog(b);
    if (done) {
        iocb->ki_pos += done;
        atomic64_add(done, &short_read_stats[SR_BYTES]);
        file_accessed(iocb->ki_filp);
        return done;
    }
    return ret;
}
