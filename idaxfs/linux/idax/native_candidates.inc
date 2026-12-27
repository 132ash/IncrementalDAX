// SPDX-License-Identifier: GPL-2.0-only
/* Frozen query for R/W. No scan of neighboring XArray slots. The page
 * check is advisory; handoff_run locks and validates each folio again. */
static struct inode *handoff_inode(struct native_catalog *c, unsigned long ino)
{
    struct catalog_inode *ci;
    struct inode *inode;
    rcu_read_lock();
    xa_lock_irq(&c->inodes);
    ci = xa_load(&c->inodes, ino);
    inode = ci && !xa_is_zero(ci) && ci->mapping ? ci->mapping->host : NULL;
    xa_unlock_irq(&c->inodes);
    if (inode) inode = igrab(inode);
    rcu_read_unlock();
    return inode;
}

struct handoff_span {
    u64 logical, physical, length, offset;
    struct block_source *source;
};

static bool handoff_resident(struct address_space *mapping, pgoff_t index,
                              struct handoff_page *page)
{
    struct folio *folio;
    struct buffer_head *bh;
    bool found = false;
    xa_lock_irq(&mapping->i_pages);
    folio = xa_load(&mapping->i_pages, index);
    if (!folio || xa_is_value(folio) || !folio_trylock(folio)) goto out;
    if (folio->mapping != mapping || folio->index != index || folio_order(folio) ||
        folio_test_dirty(folio) || folio_test_writeback(folio) ||
        !folio_test_uptodate(folio)) goto unlock;
    found = true;
    if (page->ready) {
        /* Layout changes normally invalidate the entire file. Additionally
         * require the resident buffer still to name the submitted block.
         * Reclaim may have discarded the buffers; re-resolve in that case. */
        bh = folio_buffers(folio);
        if (!bh || bh->b_size != PAGE_SIZE || !buffer_mapped(bh) ||
            buffer_delay(bh) || buffer_unwritten(bh) || buffer_dirty(bh) ||
            buffer_write_io_error(bh) || (bh->b_blocknr << PAGE_SHIFT) != page->physical ||
            bh->b_bdev != mapping->host->i_sb->s_bdev) {
            page->ready = false;
            atomic64_inc(&journal_counts[J_REJECT]);
        }
    }
unlock:
    folio_unlock(folio);
out:
    xa_unlock_irq(&mapping->i_pages);
    return found;
}

/* Independent extent query for the small diagnostic only. No cache hits
 * here: check tree masking, current binding identity and body offset too. */
static bool handoff_verify(struct native_catalog *c, struct inode *inode, u64 logical,
                             struct handoff_page *page)
{
    u64 physical, mapped, offset, length;
    struct block_source *source;
    if (inode->i_op->idax_map(inode, logical, PAGE_SIZE, &physical, &mapped) != 1 ||
        physical != page->physical || mapped < PAGE_SIZE) return false;
    return !block_lookup(c, physical, PAGE_SIZE, &offset, &length, &source) &&
        source && length >= PAGE_SIZE && source->binding == page->binding &&
        offset == page->offset;
}

static bool handoff_resolve(struct native_catalog *c, struct inode *inode, pgoff_t index,
                            struct handoff_page *page, unsigned int run,
                            struct handoff_span *map, struct handoff_span *body)
{
    u64 logical = (u64)index << PAGE_SHIFT;
    u64 length = (u64)run << PAGE_SHIFT;
    u64 physical, delta;
    bool reuse = page->ready && !page->inflight && !page->mapped_write;
    page->binding = NULL;
    if (!reuse) {
        if (logical < map->logical || logical - map->logical >= map->length) {
            atomic64_inc(&journal_counts[J_MAP]);
            map->logical = logical;
            if (inode->i_op->idax_map(inode, logical, length, &map->physical,
                                      &map->length) != 1 ||
                !PAGE_ALIGNED(map->length) || !map->length) {
                map->length = 0;
                return false;
            }
            map->length = min(length, map->length);
        }
        delta = logical - map->logical;
        physical = map->physical + delta;
        length = min(length, map->length - delta);
    } else physical = page->physical;
    if (!PAGE_ALIGNED(physical)) return false;
    if (physical < body->physical || physical - body->physical >= body->length ||
        logical < body->logical || logical - body->logical != physical - body->physical) {
        atomic64_inc(&journal_counts[J_LOOKUP]);
        body->logical = logical;
        body->physical = physical;
        if (block_lookup(c, physical, length, &body->offset, &body->length, &body->source)) {
            body->length = 0;
            return false;
        }
        body->length = min(body->length, length);
    }
    delta = physical - body->physical;
    if (!body->source || body->length - delta < PAGE_SIZE ||
        !PAGE_ALIGNED(body->offset + delta)) return false;
    page->binding = body->source->binding;
    page->physical = physical;
    page->offset = body->offset + delta;
    if (reuse) {
        if (handoff_traced(inode) && !handoff_verify(c, inode, logical, page)) {
            atomic64_inc(&journal_counts[J_ERRORS]);
            page->binding = NULL;
            return false;
        }
        atomic64_inc(&journal_counts[J_REUSE]);
        HANDOFF_TRACE(inode, index, w->reused++);
    }
    return true;
}

static struct handoff_file *handoff_next_file(struct handoff_batch *batch, unsigned long ino)
{
    struct rb_node *node = batch->files.rb_node;
    struct handoff_file *next = NULL;
    while (node) {
        struct handoff_file *f = rb_entry(node, struct handoff_file, node);
        if (f->ino < ino) node = node->rb_right;
        else { next = f; node = node->rb_left; }
    }
    return next;
}

static struct handoff_window *handoff_next_window(struct handoff_file *f, pgoff_t index)
{
    struct rb_node *node = f->windows.rb_node;
    struct handoff_window *next = NULL;
    while (node) {
        struct handoff_window *w = rb_entry(node, struct handoff_window, node);
        if (w->first + HANDOFF_WINDOW <= index) node = node->rb_right;
        else { next = w; node = node->rb_left; }
    }
    return next;
}

/* Walk only the sealed write set. A missing window may represent a hole
 * of arbitrary size. Never dereference a folio merely to discover work. */
static unsigned int indexed_next(struct handoff_file *f, pgoff_t *index, pgoff_t end)
{
    while (*index < end) {
        unsigned long *bits = &f->changed;
        pgoff_t first = 0;
        unsigned int bit, limit;

        if (*index >= HANDOFF_WINDOW) {
            struct handoff_window *w = handoff_next_window(f, *index);
            if (!w || w->first >= end) break;
            first = w->first;
            bits = w->changed;
        }
        limit = min_t(pgoff_t, HANDOFF_WINDOW, end - first);
        bit = find_next_bit(bits, limit, *index > first ? *index - first : 0);
        *index = first + bit;
        if (bit < limit)
            return find_next_zero_bit(bits, limit, bit) - bit;
    }
    return 0;
}

/* Resolve a contiguous prefix against the committed block root. Do not
 * cache a pre-writeback physical address, even for mmap writes. */
static unsigned int indexed_span(struct native_catalog *c, struct inode *inode,
        pgoff_t index, unsigned int run, struct idax_extent *out)
{
    struct handoff_span map = {}, body = {};
    struct handoff_page page = {};
    struct idax_extent *binding;

    if (!handoff_resolve(c, inode, index, &page, run, &map, &body)) return 0;
    binding = &page.binding->extent;
    *out = (struct idax_extent){(u64)index << PAGE_SHIFT, page.offset,
        round_down(body.length, PAGE_SIZE), binding->binding, binding->generation};
    return out->length >> PAGE_SHIFT;
}

static unsigned int indexed_collect(struct native_catalog *c, struct inode *inode,
        struct handoff_file *f, struct idax_catalog_ranges *a,
        struct idax_catalog_range *rows, unsigned int capacity, unsigned int *budget)
{
    u64 size = i_size_read(inode);
    pgoff_t index = a->page;
    unsigned int count = 0;

    if (!mapping_idax_native(inode->i_mapping) || !READ_ONCE(inode->i_mapping->nrpages))
        return 0;
    while (count < capacity && *budget) {
        struct idax_extent e, *prev = count ? &rows[count - 1].extent : NULL;
        unsigned int run = indexed_next(f, &index, size >> PAGE_SHIFT);
        unsigned int resolved, step;

        if (!run) break;
        resolved = indexed_span(c, inode, index, min(run, *budget), &e);
        step = resolved ?: 1;
        *budget -= step;
        index += step;
        atomic64_add(step, &journal_counts[J_CANDIDATE]);
        handoff_candidates(f->ino, step);
        if (!resolved) continue;
        atomic64_add(resolved, &journal_counts[J_RESOLVED]);
        if (prev && prev->logical + prev->length == e.logical &&
            prev->binding == e.binding && prev->generation == e.generation &&
            prev->offset + prev->length == e.offset && prev->length + e.length <= SZ_64M)
            prev->length += e.length;
        else
            rows[count++] = (struct idax_catalog_range){f->ino, f->generation, size, e};
    }
    a->page = index;
    return count;
}

/* Recheck the returned coordinates and identity without trusting userspace
 * or keeping a second per-page table of resolved bindings. */
static bool indexed_validate(struct native_catalog *c, struct inode *inode,
        struct handoff_file *f, struct idax_extent *extents, unsigned int count)
{
    u64 size = i_size_read(inode);
    unsigned int n;

    if (!mapping_idax_native(inode->i_mapping) || !inode->i_op->idax_map ||
        size < c->block->minimum || !inode->i_nlink ||
        inode->i_blkbits != PAGE_SHIFT || IS_ENCRYPTED(inode)) return false;
    for (n = 0; n < count; n++) {
        struct idax_extent *e = &extents[n];
        u64 delta = 0;

        if (!PAGE_ALIGNED(e->logical | e->offset | e->length) || !e->length ||
            e->length > SZ_64M || e->logical > size || e->length > size - e->logical ||
            e->offset > U64_MAX - e->length) return false;
        while (delta < e->length) {
            struct idax_extent check;
            pgoff_t index = (e->logical + delta) >> PAGE_SHIFT;
            unsigned int run = indexed_next(f, &index, (e->logical + e->length) >> PAGE_SHIFT);
            if (!run || (u64)index << PAGE_SHIFT != e->logical + delta ||
                !indexed_span(c, inode, index, run, &check) ||
                check.binding != e->binding || check.generation != e->generation ||
                check.offset != e->offset + delta) return false;
            delta += check.length;
        }
    }
    return true;
}

/* Bound both the response and the amount of no-output work per ioctl. */
static unsigned int handoff_collect(struct native_catalog *c, struct inode *inode,
        struct handoff_file *f, struct idax_catalog_ranges *a,
        struct idax_catalog_range *rows, unsigned int capacity, unsigned int *budget)
{
    struct handoff_span map = {}, body = {};
    struct handoff_window *window;
    u64 size = i_size_read(inode), previous = 0;
    unsigned int count = 0;
    if (size < c->block->minimum || !inode->i_op->idax_map || !inode->i_nlink ||
        inode->i_blkbits != PAGE_SHIFT || IS_ENCRYPTED(inode)) return 0;
    if (indexed_handoff())
        return indexed_collect(c, inode, f, a, rows, capacity, budget);
    while (count < capacity && *budget && a->page < (size >> PAGE_SHIFT)) {
        unsigned long *bits;
        unsigned int bit, limit, last;
        struct handoff_page *pages;
        pgoff_t first;
        if (a->page < ARRAY_SIZE(f->small)) {
            first = 0;
            limit = ARRAY_SIZE(f->small);
            bits = &f->changed; pages = f->small;
        } else {
            window = handoff_next_window(f, a->page);
            if (!window) break;
            first = window->first;
            limit = HANDOFF_WINDOW;
            bits = window->changed; pages = window->pages;
        }
        if (first >= size >> PAGE_SHIFT) break;
        limit = min_t(u64, limit, (size >> PAGE_SHIFT) - first);
        bit = a->page > first ? a->page - first : 0;
        while ((bit = find_next_bit(bits, limit, bit)) < limit) {
            last = find_next_zero_bit(bits, limit, bit);
            for (; bit < last; bit++) {
                pgoff_t index = first + bit;
                struct handoff_page *page = &pages[bit];
                struct idax_extent *prev = count ? &rows[count - 1].extent : NULL;
                struct idax_extent *binding;
                u64 logical = (u64)index << PAGE_SHIFT;
                a->page = index + 1;
                (*budget)--;
                atomic64_inc(&journal_counts[J_CANDIDATE]);
                handoff_candidates(f->ino, 1);
                if (!handoff_resident(inode->i_mapping, index, page)) goto next;
                atomic64_inc(&journal_counts[J_RESIDENT]);
                if (!handoff_resolve(c, inode, index, page, last - bit, &map, &body)) goto next;
                atomic64_inc(&journal_counts[J_RESOLVED]);
                binding = &page->binding->extent;
                if (prev && prev->logical + prev->length == logical &&
                    previous + PAGE_SIZE == page->physical &&
                    prev->binding == binding->binding && prev->generation == binding->generation &&
                    prev->offset + prev->length == page->offset && prev->length < SZ_64M)
                    prev->length += PAGE_SIZE;
                else
                    rows[count++] = (struct idax_catalog_range){f->ino, f->generation, size,
                        {logical, page->offset, PAGE_SIZE, binding->binding, binding->generation}};
                previous = page->physical;
next:
                if (count == capacity || !*budget) return count;
            }
        }
        a->page = first + limit;
    }
    return count;
}

static int handoff_ranges(struct native_catalog *c, struct idax_catalog_ranges *a,
        struct idax_catalog_range *rows, unsigned int *count, unsigned int capacity)
{
    unsigned int budget = 16384;
    while (*count < capacity && budget && a->visited < 1024 && a->ino != U64_MAX) {
        struct handoff_file *f;
        struct inode *inode = NULL;
        mutex_lock(&c->lock);
        if (a->epoch != c->epoch) { mutex_unlock(&c->lock); return -ESTALE; }
        f = handoff_next_file(&c->sealed, a->ino);
        if (!f || c->sealed.epoch != a->epoch) {
            mutex_unlock(&c->lock);
            a->ino = U64_MAX;
            break;
        }
        if (a->ino != f->ino) a->page = 0;
        a->ino = f->ino;
        a->visited++;
        if (!f->invalid) {
            atomic64_inc(&journal_counts[J_QUERY]);
            handoff_visit(f->ino);
            inode = handoff_inode(c, f->ino);
            if (inode && inode->i_generation == f->generation)
                *count += handoff_collect(c, inode, f, a, rows + *count, capacity - *count, &budget);
        }
        if (*count < capacity && budget) { a->ino++; a->page = 0; }
        mutex_unlock(&c->lock);
        if (inode) iput(inode);
        cond_resched();
    }
    return 0;
}

/* Never trust a round-tripped file coordinate, binding or offset. */
static bool handoff_validate(struct native_catalog *c, struct inode *inode, u64 epoch,
                             struct idax_extent *extents, unsigned int count)
{
    struct handoff_file *f;
    unsigned int n;
    bool ok = false;
    mutex_lock(&c->lock);
    if (epoch != c->epoch || epoch != c->sealed.epoch) goto out;
    f = handoff_file_get(&c->sealed, inode, false);
    if (!f) goto out;
    if (indexed_handoff()) {
        ok = indexed_validate(c, inode, f, extents, count);
        goto out;
    }
    for (n = 0; n < count; n++) {
        struct idax_extent *e = extents + n;
        u64 delta;
        if (!PAGE_ALIGNED(e->logical | e->offset | e->length) ||
            !e->length || e->length > SZ_64M) goto out;
        for (delta = 0; delta < e->length; delta += PAGE_SIZE) {
            struct handoff_page *page = handoff_slot(&c->sealed, f,
                (e->logical + delta) >> PAGE_SHIFT, false, NULL);
            if (!page || !page->binding || page->binding->extent.binding != e->binding ||
                page->binding->extent.generation != e->generation ||
                page->offset != e->offset + delta) goto out;
        }
    }
    ok = true;
out:
    mutex_unlock(&c->lock);
    return ok;
}
