/* An EOF fragment always has an ordinary folio. Copy only its valid bytes
 * from the immutable source and zero the remainder before publication. */
static int catalog_fill_tail(struct address_space *mapping, pgoff_t first,
                             pgoff_t last)
{
    struct inode *inode = mapping->host;
    struct native_catalog *c = inode->i_sb->s_idax_catalog;
    struct catalog_inode *ci;
    struct native_binding *b = NULL;
    struct native_read_window *window;
    struct folio *folio;
    loff_t size = i_size_read(inode);
    pgoff_t index = size >> PAGE_SHIFT;
    u64 logical = (u64)index << PAGE_SHIFT, offset = 0, epoch = 0, sequence = 0;
    u64 prepare_offset = 0, prepare_bytes = PAGE_SIZE;
    unsigned int bytes = size & (PAGE_SIZE - 1), n, nofs;
    bool prepare;
    int ret;

    if (!tail_read || !c || (tail_small_files && size >= SZ_512K) ||
        !bytes || index < first || index >= last ||
        catalog_range_present(mapping, index, index + 1)) return 0;
    nofs = memalloc_nofs_save();
    filemap_invalidate_lock(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (!ci || ci->generation != inode->i_generation ||
        (ci->dirty && logical < catalog_dirty_last(ci) && size > catalog_dirty_first(ci)))
        goto unlock;
    for (n = 0; n < ci->count; n++) {
        struct catalog_extent *e = &ci->extents[n];
        if (logical < e->logical || logical - e->logical >= e->length ||
            PAGE_SIZE > e->length - (logical - e->logical)) continue;
        b = e->binding;
        refcount_inc(&b->refs);
        offset = e->offset + logical - e->logical;
        /* The activation already requests the adjacent complete pages.
         * Prepare their bounded suffix together with EOF before its copy
         * faults, so a tail does not start a separate one-page source read. */
        prepare_offset = e->offset + max_t(u64, e->logical,
            max_t(u64, (u64)first << PAGE_SHIFT,
                  logical >= (SZ_64K - PAGE_SIZE) ? logical - (SZ_64K - PAGE_SIZE) : 0)) - e->logical;
        prepare_offset = max(prepare_offset, round_down(offset, (u64)SZ_2M));
        prepare_bytes = offset + PAGE_SIZE - prepare_offset;
        epoch = c->epoch;
        sequence = READ_ONCE(mapping->idax_catalog_seq);
        break;
    }
unlock:
    mutex_unlock(&c->lock);
    filemap_invalidate_unlock(mapping);
    if (!b) goto restore;
    atomic64_inc(&tail_read_stats[TR_ATTEMPTS]);
    folio = filemap_alloc_folio(mapping_gfp_mask(mapping), 0, NULL);
    if (!folio) goto fallback;
    window = read_window_get(b, prepare_offset, prepare_bytes, &prepare);
    if (IS_ERR(window)) { folio_put(folio); goto fallback; }
    if (prepare) native_read_prepare(b, prepare_offset, prepare_bytes);
    memcpy(folio_address(folio), (void __force *)window->address +
           (offset & (SZ_2M - 1)), bytes);
    memset(folio_address(folio) + bytes, 0, PAGE_SIZE - bytes);
    read_window_put(b, window);
    folio_mark_uptodate(folio);

    filemap_invalidate_lock(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (c->epoch != epoch || mapping->idax_catalog_seq != sequence ||
        i_size_read(inode) != size || !ci || ci->generation != inode->i_generation ||
        (ci->dirty && logical < catalog_dirty_last(ci) && size > catalog_dirty_first(ci))) {
        atomic64_inc(&tail_read_stats[TR_STALE]);
    } else {
        ret = filemap_add_folio(mapping, folio, index, mapping_gfp_mask(mapping));
        if (!ret) {
            folio_unlock(folio);
            atomic64_inc(&tail_read_stats[TR_FILLED]);
            atomic64_add(bytes, &tail_read_stats[TR_BYTES]);
        } else atomic64_inc(&tail_read_stats[ret == -EEXIST ? TR_EXISTING : TR_FALLBACK]);
    }
    mutex_unlock(&c->lock);
    filemap_invalidate_unlock(mapping);
    folio_put(folio);
    goto put;
fallback:
    atomic64_inc(&tail_read_stats[TR_FALLBACK]);
put:
    native_binding_put_catalog(b);
restore:
    memalloc_nofs_restore(nofs);
    return 0;
}
