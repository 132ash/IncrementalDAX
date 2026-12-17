/* Immutable sector tree read directly from shared source mappings. ext4 owns
 * file layout; this cache retains only the last requested window per inode.
 * Dirty intervals remain authoritative until a durable root is committed. */
#define BLOCK_VALUE ((1ULL << 54) - 1)
#define BLOCK_KIND (3ULL << 62)
#define BLOCK_BODY (1ULL << 62)
#define BLOCK_NODE (2ULL << 62)
struct block_source { struct native_binding *binding; u64 offset, length; };
struct native_block_root {
    u64 generation, image_bytes, entry, minimum;
    unsigned int level, mask_count, mask_used, resources;
    struct idax_block_mutable *mask;
    DECLARE_BITMAP(unshared, 256);
    struct block_source sources[2][256];
};

static void block_root_free(struct native_block_root *root)
{
    unsigned int kind, slot;
    if (!root) return;
    for (kind = 0; kind < 2; kind++)
        for (slot = 0; slot < 256; slot++)
            if (root->sources[kind][slot].binding)
                native_binding_put_catalog(root->sources[kind][slot].binding);
    kvfree(root->mask);
    kvfree(root);
}

/* Return one maximal tree span. Adjacent physical spans are joined by the
 * caller, including sector leaves at page and ext4 extent boundaries. */
static int block_lookup(struct native_catalog *c, u64 logical, u64 wanted, u64 *offset,
                        u64 *length, struct block_source **source)
{
    struct native_block_root *root = c->block;
    u64 sector = logical >> 9, entry = root->entry, span = 0;
    unsigned int level = root->level;
    c->block_lookups++;
    if (logical >= root->image_bytes) return -EIO;
    while ((entry & BLOCK_KIND) == BLOCK_NODE) {
        struct block_source *s = &root->sources[1][(entry >> 54) & 255];
        struct native_read_window *w;
        u64 file_offset, address, child;
        bool prepare;
        if (!level || !s->binding || !(entry & BLOCK_VALUE)) return -EIO;
        file_offset = (entry & BLOCK_VALUE) << PAGE_SHIFT;
        if (file_offset >= s->length || s->length - file_offset < PAGE_SIZE) return -EIO;
        child = (sector >> (9 * (level - 1))) & 511;
        address = s->offset + file_offset + child * sizeof(u64);
        w = read_window_get(s->binding, address, sizeof(u64), &prepare);
        if (IS_ERR(w)) return PTR_ERR(w);
        entry = readq(w->address + (address & (SZ_2M - 1)));
        if ((entry & BLOCK_KIND) != BLOCK_NODE) {
            u64 sectors = 1ULL << (9 * (level - 1));
            u64 bytes = sectors << 9, run = 1;
            span = bytes - (logical & (bytes - 1));
            /* Read adjacent terminal entries while the node window is held.
             * Sector leaves for one physical run need one tree traversal. */
            while (child + run < 512 && span < wanted) {
                u64 adjacent = readq(w->address + (address & (SZ_2M - 1)) + run * sizeof(u64));
                if ((entry & BLOCK_KIND) == BLOCK_BODY) {
                    u64 advance = run * sectors;
                    if (advance > BLOCK_VALUE - (entry & BLOCK_VALUE) ||
                        adjacent != entry + advance) break;
                } else if (adjacent != entry) break;
                span += bytes;
                run++;
            }
        }
        read_window_put(s->binding, w);
        c->block_nodes++;
        level--;
    }
    *length = min_t(u64, span ? span : (1ULL << (9 * level + 9)) -
        (logical & ((1ULL << (9 * level + 9)) - 1)), root->image_bytes - logical);
    *source = NULL;
    if ((entry & BLOCK_KIND) == BLOCK_BODY) {
        struct block_source *s = &root->sources[0][(entry >> 54) & 255];
        u64 relative = ((entry & BLOCK_VALUE) + (sector & ((1ULL << (9 * level)) - 1))) << 9;
        if (test_bit((entry >> 54) & 255, root->unshared)) goto masked;
        if (!s->binding || relative >= s->length || *length > s->length - relative) return -EIO;
        *offset = s->offset + relative;
        *source = s;
    } else if (entry && (entry & BLOCK_KIND) != BLOCK_KIND) return -EIO;
masked:
    if (root->mask_count) {
        unsigned int lo = 0, hi = root->mask_count;
        while (lo < hi) {
            unsigned int mid = lo + (hi - lo) / 2;
            struct idax_block_mutable *m = &root->mask[mid];
            if (m->logical + m->length <= logical) lo = mid + 1;
            else hi = mid;
        }
        if (lo < root->mask_count) {
            struct idax_block_mutable *m = &root->mask[lo];
            if (m->logical <= logical) {
                *source = NULL;
                *length = min(*length, m->logical + m->length - logical);
            } else *length = min(*length, m->logical - logical);
        }
    }
    return 0;
}

static int block_resolve(struct address_space *mapping, pgoff_t first, pgoff_t last)
{
    struct inode *inode = mapping->host;
    struct native_catalog *c = READ_ONCE(inode->i_sb->s_idax_catalog);
    struct catalog_inode *ci, *fresh = NULL;
    struct catalog_extent *extents = NULL;
    u64 begin = (u64)first << PAGE_SHIFT, end = (u64)last << PAGE_SHIFT, pos;
    unsigned int count = 0, capacity = 16, n, nofs;
    int ret = 0;
    if (!c || !READ_ONCE(c->block) || !inode->i_op->idax_map || first >= last) return 0;
    if (i_size_read(inode) < SZ_512K) {
        begin = 0; end = ALIGN(i_size_read(inode), PAGE_SIZE);
    }
    end = min3(end, ALIGN((u64)i_size_read(inode), PAGE_SIZE), begin + SZ_64M);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    /* File writes invalidate through CATALOG_DIRTY and commit replaces those
     * records. A clean file still names the same immutable bytes after an
     * unrelated root update, so retain its resolved source references. */
    if (ci && ci->generation == inode->i_generation && ci->resolved_epoch &&
        (!ci->dirty || ci->resolved_epoch == c->epoch) &&
        ci->resolved_first <= begin && ci->resolved_last >= end) {
        ci->resolved_epoch = c->epoch;
        mutex_unlock(&c->lock); return 0;
    }
    mutex_unlock(&c->lock);
    nofs = memalloc_nofs_save();
    filemap_invalidate_lock(mapping);
    mutex_lock(&c->lock);
    ci = xa_load(&c->inodes, inode->i_ino);
    if (ci && ci->generation == inode->i_generation && ci->resolved_epoch &&
        (!ci->dirty || ci->resolved_epoch == c->epoch) &&
        ci->resolved_first <= begin && ci->resolved_last >= end) {
        ci->resolved_epoch = c->epoch; goto out;
    }
    if (i_size_read(inode) < c->block->minimum) {
        catalog_remember_absent(c, mapping);
        goto out;
    }
    extents = kvcalloc(capacity, sizeof(*extents), GFP_NOFS);
    if (!extents) { ret = -ENOMEM; goto out; }
    for (pos = begin; pos < end;) {
        u64 physical = 0, mapped = 0, done = 0;
        ret = inode->i_op->idax_map(inode, pos, end - pos, &physical, &mapped);
        if (ret == -EOPNOTSUPP) { ret = 0; break; }
        if (ret < 0) goto out;
        if (!mapped || !PAGE_ALIGNED(mapped)) { ret = -EIO; goto out; }
        mapped = min(mapped, end - pos);
        if (!ret) { pos += mapped; continue; }
        while (done < mapped) {
            struct block_source *s;
            u64 offset = 0, length;
            ret = block_lookup(c, physical + done, mapped - done, &offset, &length, &s);
            if (ret) goto out;
            length = min(length, mapped - done);
            if (s) {
                struct catalog_extent *previous = count ? &extents[count - 1] : NULL;
                if (previous && previous->binding == s->binding &&
                    previous->logical + previous->length == pos + done &&
                    previous->offset + previous->length == offset) previous->length += length;
                else {
                    if (count == 4096) { end = pos + done; goto collected; }
                    if (count == capacity) {
                        struct catalog_extent *expanded;
                        expanded = kvrealloc(extents, capacity * 2 * sizeof(*extents), GFP_NOFS);
                        if (!expanded) { ret = -ENOMEM; goto out; }
                        extents = expanded; capacity *= 2;
                    }
                    extents[count++] = (struct catalog_extent){s->binding, pos + done, offset, length};
                }
            }
            done += length;
        }
        pos += mapped;
    }
collected:
    fresh = kvzalloc(struct_size(fresh, extents, count), GFP_NOFS);
    if (!fresh) { ret = -ENOMEM; goto out; }
    fresh->generation = inode->i_generation;
    fresh->resolved_epoch = c->epoch;
    fresh->resolved_first = begin; fresh->resolved_last = end;
    for (n = 0; n < count; n++) {
        struct catalog_extent e = extents[n];
        u64 skip = ALIGN(e.logical, PAGE_SIZE) - e.logical;
        if (e.length <= skip) continue;
        e.logical += skip; e.offset += skip; e.length = (e.length - skip) & PAGE_MASK;
        if (!e.length || !PAGE_ALIGNED(e.offset)) continue;
        refcount_inc(&e.binding->refs);
        binding_density_update(e.binding, e.offset, e.length, 1);
        fresh->extents[fresh->count++] = e;
    }
    ret = xa_reserve_irq(&c->inodes, inode->i_ino, GFP_NOFS);
    if (ret) goto out;
    xa_lock_irq(&c->inodes);
    if (ci && ci->generation == inode->i_generation) {
        fresh->mapping = ci->mapping; fresh->accessed = ci->accessed;
        fresh->dirty = ci->dirty; fresh->state = ci->state;
        ci->state.changes = NULL;
    }
    __xa_store(&c->inodes, inode->i_ino, fresh, GFP_NOWAIT);
    xa_unlock_irq(&c->inodes);
    if (ci) {
        c->bytes -= catalog_inode_bytes(ci);
        /* The dirty allocation moved to fresh. */
        c->bytes -= catalog_change_bytes(fresh->state.changes);
        catalog_inode_free(ci);
    }
    c->bytes += catalog_inode_bytes(fresh);
    c->block_resolves++;
    WRITE_ONCE(mapping->idax_catalog_epoch, 0);
    catalog_accessed(c, fresh, mapping);
    fresh = NULL;
out:
    catalog_inode_free(fresh);
    kvfree(extents);
    mutex_unlock(&c->lock);
    filemap_invalidate_unlock(mapping);
    memalloc_nofs_restore(nofs);
    return ret;
}

long idax_native_block_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_block_request a;
    struct native_catalog *c;
    struct native_block_root *root;
    struct file *file;
    void *rows = NULL;
    u64 values[8];
    size_t row_bytes = 0;
    unsigned int n, nofs;
    int ret = 0;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    file = fget(a.fd);
    if (!file) return -EBADF;
    c = file_inode(file)->i_sb->s_idax_catalog;
    if (!c || c->dev != d) { ret = -ENODEV; goto put; }
    if (a.operation != 4 && file_inode(file)->i_sb->s_writers.frozen != SB_FREEZE_COMPLETE) {
        ret = -EBUSY; goto put;
    }
    /* User buffers may fault on this filesystem. Copy the bounded batches
     * before taking catalog/device locks, and return statistics after unlock. */
    if (a.operation == 1) {
        if (a.count > 512) { ret = -EINVAL; goto put; }
        row_bytes = a.count * sizeof(struct idax_block_resource);
    } else if (a.operation == 2) {
        if (a.count > 2048) { ret = -EINVAL; goto put; }
        row_bytes = a.count * sizeof(struct idax_block_mutable);
    }
    if (row_bytes) {
        rows = memdup_user(u64_to_user_ptr(a.rows), row_bytes);
        if (IS_ERR(rows)) { ret = PTR_ERR(rows); rows = NULL; goto put; }
    }
    nofs = memalloc_nofs_save();
    if (a.operation == 1) mutex_lock(&d->lock);
    mutex_lock(&c->lock);
    root = c->pending_block;
    if (a.operation == 0) {
        if (root || a.level < 1 || a.level > 6 || !a.image_bytes ||
            !PAGE_ALIGNED(a.image_bytes) || a.image_bytes / 512 > (1ULL << (9 * a.level)) ||
            a.mutable_count > (1 << 20) || a.minimum > LLONG_MAX || a.flags) { ret = -EINVAL; goto out; }
        root = kvzalloc(sizeof(*root), GFP_NOFS);
        if (!root) { ret = -ENOMEM; goto out; }
        root->generation = a.generation; root->image_bytes = a.image_bytes;
        root->entry = a.entry; root->level = a.level; root->minimum = a.minimum;
        root->mask_count = a.mutable_count;
        root->mask = kvcalloc(root->mask_count, sizeof(*root->mask), GFP_NOFS);
        if (root->mask_count && !root->mask) { block_root_free(root); ret = -ENOMEM; goto out; }
        c->pending_block = root;
    } else if (a.operation == 1 && root) {
        if (a.count > 512) { ret = -EINVAL; goto out; }
        for (n = 0; n < a.count; n++) {
            struct idax_block_resource r = ((struct idax_block_resource *)rows)[n];
            struct idax_extent e;
            struct block_source *s;
            struct native_binding *b;
            if (r.kind > 2 || r.slot >= 256) { ret = -EINVAL; break; }
            if (r.kind == 2) {
                if (root->sources[0][r.slot].binding || test_and_set_bit(r.slot, root->unshared)) {
                    ret = -EINVAL; break;
                }
                root->resources++; continue;
            }
            if (root->sources[r.kind][r.slot].binding || (!r.kind && test_bit(r.slot, root->unshared))) {
                ret = -EINVAL; break;
            }
            e = (struct idax_extent){0, r.offset, r.length, r.binding, r.generation};
            b = catalog_binding_get(c, &e);
            if (IS_ERR(b)) { ret = PTR_ERR(b); break; }
            s = &root->sources[r.kind][r.slot];
            *s = (struct block_source){b, r.offset, r.length};
            root->resources++;
        }
    } else if (a.operation == 2 && root) {
        if (a.count > 2048 || a.count > root->mask_count - root->mask_used) { ret = -EINVAL; goto out; }
        for (n = 0; n < a.count; n++) {
            struct idax_block_mutable m = ((struct idax_block_mutable *)rows)[n];
            if (!m.length || (m.logical | m.length) & 511 || m.logical >= root->image_bytes ||
                m.length > root->image_bytes - m.logical || (root->mask_used &&
                m.logical < root->mask[root->mask_used - 1].logical + root->mask[root->mask_used - 1].length)) {
                ret = -EINVAL; break;
            }
            root->mask[root->mask_used++] = m;
        }
    } else if (a.operation == 3 && root) {
        struct native_block_root *old = c->block;
        struct catalog_inode *ci;
        unsigned long ino;
        if (root->mask_used != root->mask_count || a.count != root->resources) { ret = -EINVAL; goto out; }
        c->block = root; c->pending_block = NULL;
        WRITE_ONCE(c->epoch, c->epoch + 1);
        if (READ_ONCE(handoff_mode)) handoff_rotate(c);
        xa_for_each_marked(&c->inodes, ino, ci, CATALOG_DIRTY) {
            struct catalog_inode *fresh = kzalloc(sizeof(*fresh), GFP_NOFS);
            if (fresh) {
                catalog_dirty_mark(c, ino, false);
                fresh->generation = ci->generation;
                xa_lock_irq(&c->inodes);
                fresh->mapping = ci->mapping; fresh->accessed = ci->accessed;
                __xa_store(&c->inodes, ino, fresh, GFP_NOWAIT);
                xa_unlock_irq(&c->inodes);
                c->bytes -= catalog_inode_bytes(ci);
                c->bytes += sizeof(*fresh);
                catalog_inode_free(ci);
                continue;
            }
            /* Allocation failed after switching roots. A clean record can
             * reuse its old resolved extents across epochs. Force resolution
             * against this root and keep the full dirty mark until a later
             * successful rotation. No old range is safe to activate here. */
            ci->resolved_epoch = 0;
            if (ci->state.changes) {
                c->bytes -= catalog_change_bytes(ci->state.changes);
                catalog_change_free(ci->state.changes); ci->state.changes = NULL;
            }
        }
        /* Bound cold lookup-cache retirement independently of access history.
         * Residency transitions use the same xarray lock as removal. */
        for (n = 0; n < 1024; n++) {
            unsigned long next = c->block_prune_cursor;
            bool remove;
            xa_lock_irq(&c->inodes);
            ci = xa_find(&c->inodes, &next, ULONG_MAX, XA_PRESENT);
            if (!ci) { c->block_prune_cursor = 0; xa_unlock_irq(&c->inodes); break; }
            remove = next && !ci->dirty && !ci->mapping &&
                (!ci->resolved_epoch || c->epoch - ci->resolved_epoch > 2);
            if (remove) __xa_erase(&c->inodes, next);
            c->block_prune_cursor = next == ULONG_MAX ? 0 : next + 1;
            xa_unlock_irq(&c->inodes);
            if (remove) { c->bytes -= catalog_inode_bytes(ci); catalog_inode_free(ci); c->block_pruned++; }
        }
        block_root_free(old);
        c->block_switches++;
    } else if (a.operation == 4) {
        u64 snapshot[8] = {c->block_lookups, c->block_nodes, c->block_resolves,
            c->block_switches, c->block_pruned, c->block ? c->block->generation : 0,
            c->block ? sizeof(*c->block) + c->block->mask_count * sizeof(*c->block->mask) : 0,
            c->block ? c->block->resources : 0};
        if (a.count != ARRAY_SIZE(values)) { ret = -EINVAL; goto out; }
        memcpy(values, snapshot, sizeof(values));
    } else if (a.operation == 5) {
        c->pending_block = NULL; block_root_free(root);
    } else ret = -EINVAL;
out:
    mutex_unlock(&c->lock);
    if (a.operation == 1) mutex_unlock(&d->lock);
    memalloc_nofs_restore(nofs);
    if (!ret && a.operation == 4 && copy_to_user(u64_to_user_ptr(a.rows), values, sizeof(values)))
        ret = -EFAULT;
put:
    kfree(rows);
    fput(file);
    return ret;
}
