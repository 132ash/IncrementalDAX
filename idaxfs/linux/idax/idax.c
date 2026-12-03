// SPDX-License-Identifier: GPL-2.0-only
/* Fixed shared DAX aperture plus per-view block COW. No filesystem parsing. */
#include <linux/pci.h>
#include <linux/module.h>
#include <linux/blkdev.h>
#include <linux/bio.h>
#include <linux/dax.h>
#include <linux/memremap.h>
#include <linux/miscdevice.h>
#include <linux/file.h>
#include <linux/uaccess.h>
#include <linux/highmem.h>
#include <linux/workqueue.h>
#include <linux/uio.h>
#include "upper.h"
#include "protocol.h"
#include "page_map.h"
#include "uapi.h"

#include <linux/interrupt.h>
#include "view.h"
#include "handoff.h"

bool idax_mmap_profile;
module_param_named(mmap_profile, idax_mmap_profile, bool, 0444);
MODULE_PARM_DESC(mmap_profile, "Collect mapping transition and fault counters");
static bool lazy_memmap;
module_param(lazy_memmap, bool, 0444);
MODULE_PARM_DESC(lazy_memmap, "Register source ranges and entire writable pools during control operations");

static u64 source_offset(const struct idax_extent *e, u64 logical)
{
    u64 delta = logical - e->logical;
    return (e->offset & ~IDAX_OFFSET_REPEAT) +
        (e->offset & IDAX_OFFSET_REPEAT ? offset_in_page(delta) : delta);
}

u64 idax_binding_read(struct idax_device *d, u64 index, unsigned int field)
{
    return readq(d->control + IDAX_TABLE + index * IDAX_RECORD_SIZE + field);
}

int idax_binding_ref(struct idax_device *d, const struct idax_extent *e, bool hold)
{
    if (e->binding == U64_MAX)
        return 0; /* a pending page owns no aperture range */
    writeq(e->binding, d->control + IDAX_REG_SELECT);
    writeq(e->generation, d->control + IDAX_REG_GENERATION);
    writeq(hold ? IDAX_ACQUIRE : IDAX_RELEASE, d->control + IDAX_REG_HOLD);
    return readq(d->control + IDAX_REG_RESULT) ? -ESTALE : 0;
}

/* Caller serializes control operations. The device record is immutable while
 * held. Local page counts include sparse replacements, not historical extents. */
int idax_view_get(struct idax_view *v, const struct idax_extent *e, u64 pages)
{
    struct idax_binding_usage *b;
    int ret;
    if (e->binding == U64_MAX)
        return 0;
    if (e->binding >= IDAX_MAX_BINDINGS)
        return -EINVAL;
    b = &v->bindings[e->binding];
    if (b->pages && b->generation != e->generation)
        return -ESTALE;
    if (!b->pages) {
        ret = idax_binding_ref(v->dev, e, true);
        if (ret)
            return ret;
        b->generation = e->generation;
        b->source_generation = v->generation;
        b->start = idax_binding_read(v->dev, e->binding, IDAX_OFFSET);
        b->length = idax_binding_read(v->dev, e->binding, IDAX_LENGTH);
        b->layer = idax_binding_read(v->dev, e->binding, IDAX_LAYER);
        b->file_offset = idax_binding_read(v->dev, e->binding, IDAX_FILE_OFFSET);
    }
    if (source_offset(e, e->logical) < b->start ||
        source_offset(e, e->logical) - b->start >= b->length ||
        (e->offset & IDAX_OFFSET_REPEAT ? PAGE_SIZE : e->length) >
            b->length - (source_offset(e, e->logical) - b->start)) {
        if (!b->pages)
            WARN_ON(idax_binding_ref(v->dev, e, false));
        return -ERANGE;
    }
    ret = idax_map_pages(v->dev, source_offset(e, e->logical),
                        e->offset & IDAX_OFFSET_REPEAT ? PAGE_SIZE : e->length);
    if (ret) {
        if (!b->pages)
            WARN_ON(idax_binding_ref(v->dev, e, false));
        return ret;
    }
    b->pages += pages;
    return 0;
}

void idax_view_put(struct idax_view *v, const struct idax_extent *e, u64 pages)
{
    struct idax_binding_usage *b;
    if (e->binding == U64_MAX)
        return;
    b = &v->bindings[e->binding];
    if (WARN_ON(b->pages < pages || b->generation != e->generation))
        return;
    b->pages -= pages;
    if (!b->pages)
        WARN_ON(idax_binding_ref(v->dev, e, false));
}

void idax_view_release(struct idax_view *v)
{
    unsigned int i;
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        struct idax_binding_usage *b = &v->bindings[i];
        struct idax_extent e = { .binding = i, .generation = b->generation };
        if (b->pages)
            idax_view_put(v, &e, b->pages);
    }
}

/* Initial extents stay immutable; the sparse overlay takes precedence. */
const struct idax_extent *idax_base_lookup(struct idax_view *v, u64 offset)
{
    unsigned int lo = 0, hi = v->count;
    while (lo < hi) {
        unsigned int mid = lo + (hi - lo) / 2;
        const struct idax_extent *e = &v->extents[mid];
        if (offset < e->logical)
            hi = mid;
        else if (offset - e->logical >= e->length)
            lo = mid + 1;
        else
            return e;
    }
    return NULL;
}

const struct idax_extent *idax_lookup(struct idax_view *v, u64 offset)
{
    struct idax_map_chunk *chunk = xa_load(&v->chunks, offset >> 18);
    if (chunk && (chunk->members & BIT_ULL((offset >> PAGE_SHIFT) & 63)))
        return &chunk->pages[(offset >> PAGE_SHIFT) & 63];
    const struct idax_extent *ready = xa_load(&v->ready_pages, offset >> PAGE_SHIFT);
    return ready ?: idax_base_lookup(v, offset);
}

/* Lower reads are immutable and never consult the private index. */
static int read_lower(void *context, u64 logical, void *buffer, size_t size)
{
    struct idax_view *v = context;
    while (size) {
        const struct idax_extent *e = idax_lookup(v, logical);
        size_t n;
        if (!e)
            return -ENXIO;
        if (e->binding == U64_MAX)
            return -EAGAIN;
        /* An override may begin on the next page inside a base extent. */
        n = min_t(u64, size, PAGE_SIZE - offset_in_page(logical));
        memcpy(buffer, v->dev->address + source_offset(e, logical), n);
        buffer += n;
        logical += n;
        size -= n;
    }
    return 0;
}

static bool idax_has_private(struct dax_device *dax)
{
    struct idax_view *v = dax_get_private(dax);
    return v->upper != NULL;
}

static bool idax_private_inplace(struct dax_device *dax)
{
    struct idax_view *v = dax_get_private(dax);
    return v->upper && v->upper->resident;
}

static ssize_t idax_private_rw(struct dax_device *dax, u64 pos, size_t len,
                               struct iov_iter *iter, struct address_space *mapping,
                               loff_t file_pos, u64 cookie)
{
    struct idax_view *v = dax_get_private(dax);
    size_t done = 0;
    bool write = iov_iter_rw(iter) == WRITE;
    ssize_t ret = 0;

    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    if (pos >= v->length || len > v->length - pos ||
        (write && len > PAGE_SIZE - offset_in_page(pos)))
        return -ERANGE;
    if (write)
        return v->upper ? idax_upper_rw(v->upper, pos, len, iter, read_lower, v,
                                      NULL, mapping, file_pos, cookie) : -EROFS;

    /* The caller holds the DAX SRCU read lock and the file's i_rwsem. Keep
     * shared copies inside this dispatch so a read does not look up the same
     * private page again through direct_access. Bound every run at the next
     * private page, sparse override and immutable source extent. mmap still
     * uses direct_access's single-page PFN contract. */
    while (done < len) {
        size_t shared = len - done;
        size_t n = min_t(size_t, shared, PAGE_SIZE - offset_in_page(pos));
        ret = v->upper ? idax_upper_rw(v->upper, pos, n, iter, read_lower, v,
                                     &shared, mapping, file_pos + done, cookie) : -ENODATA;
        if (ret == -ENODATA) {
            const struct idax_extent *e = idax_lookup(v, pos);
            unsigned long next = (pos >> PAGE_SHIFT) + 1;
            void *address;
            if (!e) { ret = -ENXIO; break; }
            if (e->binding == U64_MAX) { ret = -EAGAIN; break; }
            n = min_t(u64, shared, e->length - (pos - e->logical));
            if (e->offset & IDAX_OFFSET_REPEAT)
                n = min_t(size_t, n, PAGE_SIZE - offset_in_page(pos));
            if (n > PAGE_SIZE - offset_in_page(pos) &&
                xa_find(&v->ready_pages, &next, ULONG_MAX, XA_PRESENT))
                n = min_t(u64, n, ((u64)next << PAGE_SHIFT) - pos);
            if (!xa_empty(&v->chunks)) {
                struct idax_map_chunk *c = xa_load(&v->chunks, pos >> 18);
                unsigned page = (pos >> PAGE_SHIFT) & 63;
                u64 members = c && page < 63 ? c->members & (~0ULL << (page + 1)) : 0;
                u64 boundary = ((pos >> 18) + 1) << 18;
                if (members) boundary = (pos & ~((1ULL << 18) - 1)) + (__ffs64(members) << PAGE_SHIFT);
                n = min_t(u64, n, boundary - pos);
            }
            address = v->dev->address + source_offset(e, pos);
            if (v->upper)
                idax_upper_cache_shared(v->upper, mapping, file_pos + done,
                                        cookie, pos, address, n);
            ret = dax_copy_to_iter(dax, pos >> PAGE_SHIFT, address, n, iter);
            atomic64_inc(&v->dax_calls);
        }
        if (ret < 0)
            break;
        done += ret;
        pos += ret;
        if (ret < n)
            break;
    }
    return done ? done : ret;
}

static ssize_t idax_private_write(struct dax_device *dax, u64 pos, size_t len,
                                  const void *buffer, struct address_space *mapping,
                                  loff_t file_pos, u64 cookie, struct page **page,
                                  bool *invalidate)
{
    struct idax_view *v = dax_get_private(dax);
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    if (pos >= v->length || len > v->length - pos ||
        len > DAX_PRIVATE_WRITE_PAGES * PAGE_SIZE - offset_in_page(pos))
        return -ERANGE;
    return v->upper ? idax_upper_write_mapped(v->upper, pos, buffer, len,
        read_lower, v, mapping, file_pos, cookie, page, invalidate) : -EROFS;
}

static ssize_t idax_private_cached_rw(struct dax_device *dax,
                                      struct address_space *mapping, loff_t pos,
                                      size_t len, struct iov_iter *iter, u64 cookie,
                                      struct dax_write_buffer *buffer)
{
    struct idax_view *v = dax_get_private(dax);
    if (!dax_alive(dax))
        return -ENXIO;
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    return v->upper ? idax_upper_cached_rw(v->upper, mapping, pos, len, iter, cookie, buffer) : 0;
}

static int idax_private_zero(struct dax_device *dax, u64 pos, size_t len)
{
    struct idax_view *v = dax_get_private(dax);
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    if (!v->upper)
        return -EROFS;
    if (pos >= v->length || len > v->length - pos)
        return -ERANGE;
    while (len) {
        size_t n = min_t(size_t, len, PAGE_SIZE - offset_in_page(pos));
        int ret = idax_upper_zero(v->upper, pos, n, read_lower, v);
        if (ret)
            return ret;
        pos += n;
        len -= n;
    }
    return 0;
}

static long idax_direct_access(struct dax_device *dax, pgoff_t page, long nr,
                              enum dax_access_mode mode, void **kaddr,
                              unsigned long *pfn)
{
    struct idax_view *v = dax_get_private(dax);
    const struct idax_extent *e;
    u64 logical, off;
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    if (mode != DAX_ACCESS || page >= v->length >> PAGE_SHIFT || nr <= 0)
        return -ERANGE;
    logical = (u64)page << PAGE_SHIFT;
    if (v->upper) {
        struct idax_page_status status = { .logical = logical };
        idax_upper_status(v->upper, &status);
        if (status.error)
            return status.error;
        if (status.state)
            return -EOPNOTSUPP; /* RAM folios are not DAX PFNs. */
    }
    e = idax_lookup(v, logical);
    if (!e)
        return -ENXIO;
    if (e->binding == U64_MAX)
        return -EAGAIN;
    off = source_offset(e, logical);
    if (kaddr)
        *kaddr = v->dev->address + off;
    if (pfn)
        *pfn = PHYS_PFN(v->dev->physical + off);
    atomic64_inc(&v->dax_calls);
    /* A9 uses 4K PTEs only: aliases must never give one physical folio
     * conflicting compound orders, even across differently aligned views. */
    return 1;
}

static int idax_zero(struct dax_device *dax, pgoff_t page, size_t count)
{
    if (count != 1)
        return -EINVAL;
    return idax_private_zero(dax, (u64)page << PAGE_SHIFT, PAGE_SIZE);
}
static int idax_private_page(struct dax_device *dax, u64 pos, bool write,
                            struct page **page)
{
    struct idax_view *v = dax_get_private(dax);
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    if (!v->upper || !PAGE_ALIGNED(pos) || pos >= v->length)
        return -EINVAL;
    return idax_upper_page(v->upper, pos, write, page, read_lower, v);
}

static int idax_private_flush(struct dax_device *dax)
{
    struct idax_view *v = dax_get_private(dax);
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    return v->upper ? idax_upper_flush(v->upper) : 0;
}

static int idax_private_sync(struct dax_device *dax, u64 pos, u64 len, bool sync)
{
    struct idax_view *v = dax_get_private(dax);
    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current)
        return -EBUSY;
    if (pos > v->length || len > v->length - pos)
        return -EINVAL;
    if (sync && READ_ONCE(v->memory_generation))
        return v->upper ? idax_upper_flush(v->upper) : 0;
    return v->upper ? idax_upper_sync_range(v->upper, pos, len, sync) : 0;
}

static int idax_private_track(struct dax_device *dax, struct address_space *mapping,
                               pgoff_t index, struct page *page, u64 logical)
{
    struct idax_view *v = dax_get_private(dax);
    return v->upper ? idax_track(v->upper, mapping, index, page, logical) : 0;
}

static void idax_private_unmap(struct dax_device *dax, struct address_space *mapping,
                               pgoff_t first, pgoff_t count)
{
    struct idax_view *v = dax_get_private(dax);
    mutex_lock(&v->upper_lifetime);
    idax_unmapped(v->upper, mapping, first, count);
    mutex_unlock(&v->upper_lifetime);
}

static void idax_private_release(struct dax_device *dax)
{
    struct idax_view *v = dax_get_private(dax);
    /* Retired epochs can hold the last reference to an unlinked inode.
     * Finish their iput while ext4 still has its journal and orphan state. */
    flush_work(&v->retire_work);
    idax_forget_candidates(v->upper);
    idax_forget(v->upper);
    idax_upper_forget_files(v->upper);
}

static void idax_private_fault(struct dax_device *dax, bool enter)
{
    struct idax_view *v = dax_get_private(dax);
    if (enter)
        down_read(&v->fault_gate);
    else
        up_read(&v->fault_gate);
}
/* Fault-around already resolved an immutable written file extent. Cache its
 * logical offsets in one bounded call for subsequent full-page overwrites. */
static void idax_private_cache_map(struct dax_device *dax, struct address_space *mapping,
                                   loff_t pos, u64 cookie, u64 logical, size_t length)
{
    struct idax_view *v = dax_get_private(dax);
    size_t done = 0;

    if (!v->upper || logical >= v->length || length > v->length - logical)
        return;
    while (done < length) {
        const struct idax_extent *e = idax_lookup(v, logical + done);
        size_t n;
        const void *address;
        if (!e || e->binding == U64_MAX)
            return;
        address = v->dev->address + source_offset(e, logical + done);
        n = min_t(size_t, PAGE_SIZE, length - done);
        /* A lower extent can span newer per-page overrides. Resolve each
         * page before coalescing physically contiguous source addresses. */
        while (n < length - done) {
            const struct idax_extent *next = idax_lookup(v, logical + done + n);
            const void *next_address;
            if (!next || next->binding == U64_MAX)
                break;
            next_address = v->dev->address + source_offset(next, logical + done + n);
            if (next_address != address + n)
                break;
            n += min_t(size_t, PAGE_SIZE, length - done - n);
        }
        idax_upper_cache_shared(v->upper, mapping, pos + done, cookie,
                                 logical + done, address, n);
        done += n;
    }
}

static const struct dax_operations idax_dax_ops = {
    .direct_access = idax_direct_access,
    .zero_page_range = idax_zero,
    .shared = true,
    .has_private = idax_has_private,
    .private_rw = idax_private_rw,
    .private_write = idax_private_write,
    .private_cache_map = idax_private_cache_map,
    .private_cached_rw = idax_private_cached_rw,
    .private_zero = idax_private_zero,
    .private_page = idax_private_page,
    .private_flush = idax_private_flush,
    .private_inplace = idax_private_inplace,
    .private_sync = idax_private_sync,
    .private_track = idax_private_track,
    .private_unmap = idax_private_unmap,
    .private_release = idax_private_release,
    .private_fault = idax_private_fault,
    .mmap_profile = idax_mmap_profiling,
    .mmap_update = idax_mmap_update_dax,
    .mmap_event = idax_mmap_event,
};

struct idax_io {
    struct work_struct work;
    struct bio *bio;
};

/* Nested submit_bio_wait must run outside submit_bio's recursion context.
 * One ordered queue per view also orders journal writes and flush requests. */
static void idax_bio_work(struct work_struct *work)
{
    struct idax_io *io = container_of(work, struct idax_io, work);
    struct bio *bio = io->bio;
    struct idax_view *v = bio->bi_bdev->bd_disk->private_data;
    struct bio_vec bv;
    struct bvec_iter iter;
    u64 logical = (u64)bio->bi_iter.bi_sector << 9;
    bool write = bio_op(bio) == REQ_OP_WRITE;
    int ret = 0;

    if (READ_ONCE(v->paused) && READ_ONCE(v->installer) != current) {
        ret = -EBUSY;
        goto done;
    }
    if ((bio_op(bio) != REQ_OP_READ && !write && bio_op(bio) != REQ_OP_FLUSH) ||
        logical > v->length || bio->bi_iter.bi_size > v->length - logical) {
        ret = -EOPNOTSUPP;
        goto done;
    }
    if ((write || bio_op(bio) == REQ_OP_FLUSH) && !v->upper) {
        ret = -EROFS;
        goto done;
    }
    if (bio->bi_opf & REQ_PREFLUSH || bio_op(bio) == REQ_OP_FLUSH) {
        ret = idax_upper_flush(v->upper);
        if (ret || bio_op(bio) == REQ_OP_FLUSH)
            goto done;
    }
    bio_for_each_segment(bv, bio, iter) {
        unsigned int done = 0;
        void *buffer = kmap_local_page(bv.bv_page);
        while (done < bv.bv_len) {
            size_t n = min_t(size_t, bv.bv_len - done,
                             PAGE_SIZE - offset_in_page(logical));
            void *bytes = buffer + bv.bv_offset + done;
            if (write)
                ret = idax_upper_write(v->upper, logical, bytes, n, read_lower, v);
            else {
                ret = v->upper ? idax_upper_read(v->upper, logical, bytes, n) : -ENODATA;
                if (ret == -ENODATA)
                    ret = read_lower(v, logical, bytes, n);
            }
            if (ret)
                break;
            logical += n;
            done += n;
            atomic64_add(n, &v->bio_bytes);
        }
        kunmap_local(buffer);
        if (ret)
            goto done;
    }
    if (bio->bi_opf & REQ_FUA)
        ret = idax_upper_flush(v->upper);
 done:
    bio->bi_status = errno_to_blk_status(ret);
    bio_endio(bio);
    kfree(io);
}

static void idax_submit_bio(struct bio *bio)
{
    struct idax_view *v = bio->bi_bdev->bd_disk->private_data;
    struct idax_io *io = kmalloc(sizeof(*io), GFP_NOIO);
    if (!io) {
        bio->bi_status = BLK_STS_RESOURCE;
        bio_endio(bio);
        return;
    }
    io->bio = bio;
    INIT_WORK(&io->work, idax_bio_work);
    queue_work(v->io_queue, &io->work);
}

static int idax_open(struct gendisk *disk, blk_mode_t mode)
{
    struct idax_view *v = disk->private_data;
    int ret = 0;
    mutex_lock(&v->dev->lock);
    if (v->dying || v->configuring)
        ret = -ENXIO;
    else if ((mode & BLK_OPEN_WRITE) && !v->upper)
        ret = -EROFS;
    else
        v->openers++;
    mutex_unlock(&v->dev->lock);
    return ret;
}
static void idax_release(struct gendisk *disk)
{
    struct idax_view *v = disk->private_data;
    mutex_lock(&v->dev->lock);
    v->openers--;
    mutex_unlock(&v->dev->lock);
}
static const struct block_device_operations idax_fops = {
    .owner = THIS_MODULE, .submit_bio = idax_submit_bio,
    .open = idax_open, .release = idax_release,
};

/* Called with lock held; each acquired range is undone on every failure. */
static int create_view(struct idax_device *d, struct idax_create *arg, bool ranges)
{
    struct queue_limits lim = {
        .logical_block_size = PAGE_SIZE, .physical_block_size = PAGE_SIZE,
        .features = BLK_FEAT_DAX | BLK_FEAT_WRITE_CACHE | BLK_FEAT_FUA,
    };
    struct idax_view *v;
    u64 end = 0;
    unsigned int i, id;
    int ret;
    if (!arg->generation || !arg->length || !PAGE_ALIGNED(arg->length) ||
        arg->length > d->capacity || !arg->count || arg->count > IDAX_MAX_EXTENTS)
        return -EINVAL;
    for (id = 0; id < IDAX_MAX_VIEWS && d->views[id]; id++)
        ;
    if (id == IDAX_MAX_VIEWS)
        return -ENOSPC;
    v = kzalloc(sizeof(*v), GFP_KERNEL);
    if (!v)
        return -ENOMEM;
    v->dev = d;
    spin_lock_init(&v->mmap_stats_lock);
    hash_init(v->mmap_records);
    v->bindings = kvcalloc(IDAX_MAX_BINDINGS, sizeof(*v->bindings), GFP_KERNEL);
    if (!v->bindings) {
        kfree(v);
        return -ENOMEM;
    }
    xa_init(&v->ready_pages);
    xa_init(&v->chunks);
    INIT_WORK(&v->retire_work, idax_retire_work);
    init_rwsem(&v->fault_gate);
    mutex_init(&v->upper_lifetime);
    v->io_queue = alloc_ordered_workqueue("idax%u", WQ_MEM_RECLAIM, id);
    if (!v->io_queue) {
        ret = -ENOMEM;
        goto free_view;
    }
    v->count = arg->count;
    v->length = arg->length;
    v->generation = arg->generation;
    v->extents = vmemdup_array_user(u64_to_user_ptr(arg->extents), arg->count,
                                   sizeof(*v->extents));
    if (IS_ERR(v->extents)) {
        ret = PTR_ERR(v->extents);
        goto free_view;
    }
    for (i = 0; i < v->count; i++) {
        struct idax_extent *e = &v->extents[i];
        ret = -EINVAL;
        if (e->logical != end || !e->length ||
            (!ranges && (e->offset & IDAX_OFFSET_REPEAT)) ||
            !PAGE_ALIGNED(e->offset | e->length) ||
            e->length > v->length - end ||
            (e->binding != U64_MAX && e->binding >= IDAX_MAX_BINDINGS))
            goto undo;
        if (e->binding == U64_MAX) {
            if (e->length != PAGE_SIZE || e->offset || !e->generation)
                goto undo;
            end += e->length;
            continue;
        }
        ret = idax_view_get(v, e, e->length >> PAGE_SHIFT);
        if (ret)
            goto undo;
        end += e->length;
    }
    ret = -EINVAL;
    if (end != v->length)
        goto undo;
    v->disk = blk_alloc_disk(&lim, dev_to_node(&d->pci->dev));
    if (IS_ERR(v->disk)) {
        ret = PTR_ERR(v->disk);
        goto undo;
    }
    v->disk->major = d->major;
    v->disk->first_minor = id;
    v->disk->minors = 1;
    v->disk->flags |= GENHD_FL_NO_PART;
    v->disk->fops = &idax_fops;
    v->disk->private_data = v;
    snprintf(v->disk->disk_name, DISK_NAME_LEN, "idax%u", id);
    set_capacity(v->disk, v->length >> 9);
    set_disk_ro(v->disk, true);
    v->dax = alloc_dax(v, &idax_dax_ops);
    if (IS_ERR(v->dax)) {
        ret = PTR_ERR(v->dax);
        goto put_disk;
    }
    set_dax_nocache(v->dax);
    set_dax_nomc(v->dax);
    ret = dax_add_host(v->dax, v->disk);
    if (ret)
        goto put_dax;
    ret = device_add_disk(&d->pci->dev, v->disk, NULL);
    if (ret)
        goto remove_host;
    d->views[id] = v;
    arg->id = id;
    return 0;
remove_host:
    dax_remove_host(v->disk);
put_dax:
    kill_dax(v->dax);
    put_dax(v->dax);
put_disk:
    put_disk(v->disk);
undo:
    idax_view_release(v);
    kvfree(v->extents);
free_view:
    if (v->io_queue)
        destroy_workqueue(v->io_queue);
    kvfree(v->bindings);
    idax_mmap_destroy(v);
    kfree(v);
    return ret;
}

static int destroy_view(struct idax_device *d, unsigned int id)
{
    struct idax_view *v;
    if (id >= IDAX_MAX_VIEWS || !d->views[id])
        return -ENOENT;
    v = d->views[id];
    if (v->openers || v->dying || v->configuring || v->checkpoint_mount)
        return -EBUSY;
    v->dying = true;
    /* Do not hold our lock over del_gendisk: an in-flight open can need it. */
    mutex_unlock(&d->lock);
    del_gendisk(v->disk);
    destroy_workqueue(v->io_queue);
    dax_remove_host(v->disk);
    kill_dax(v->dax); /* waits for kernel direct-access readers */
    put_dax(v->dax);
    put_disk(v->disk);
    flush_work(&v->retire_work);
    idax_cancel_stage(v);
    idax_upper_close(v->upper);
    mutex_lock(&d->lock);
    d->views[id] = NULL;
    idax_view_release(v);
    idax_release_ready(v);
    idax_release_chunks(v);
    kvfree(v->extents);
    kvfree(v->bindings);
    idax_mmap_destroy(v);
    kfree(v);
    return 0;
}

static int inspect(struct idax_device *d, struct idax_inspect *arg)
{
    struct idax_view *v;
    const struct idax_extent *e;
    struct folio *folio;
    struct fd f;
    struct address_space *mapping;
    void *entry;
    unsigned long index;
    if (arg->id >= IDAX_MAX_VIEWS || !(v = d->views[arg->id]))
        return -ENOENT;
    if (v->dying || v->configuring)
        return -EBUSY;
    e = idax_lookup(v, arg->logical);
    if (!e)
        return -ERANGE;
    f = fdget(arg->fd);
    if (fd_empty(f))
        return -EBADF;
    if (file_inode(fd_file(f))->i_sb->s_bdev != v->disk->part0) {
        fdput(f);
        return -EXDEV;
    }
    mapping = fd_file(f)->f_mapping;
    arg->dax_entries = arg->data_folios = 0;
    xa_lock_irq(&mapping->i_pages);
    xa_for_each(&mapping->i_pages, index, entry) {
        if (xa_is_value(entry))
            arg->dax_entries++;
        else
            arg->data_folios++;
    }
    xa_unlock_irq(&mapping->i_pages);
    fdput(f);
    arg->pfn = arg->shares = 0;
    if (e->binding != U64_MAX) {
        arg->pfn = PHYS_PFN(d->physical + source_offset(e, arg->logical));
        folio = page_folio(pfn_to_page(arg->pfn));
        arg->shares = folio->mapping ? 1 : folio->share;
    }
    if (v->upper) {
        struct idax_page_status status = { .logical = arg->logical };
        idax_upper_status(v->upper, &status);
        if (status.state || status.error)
            arg->pfn = arg->shares = 0; /* No current shared PFN for this page. */
    }
    arg->dax_calls = atomic64_read(&v->dax_calls);
    arg->bio_bytes = atomic64_read(&v->bio_bytes);
    arg->capacity = d->capacity;
    arg->page_metadata_bytes = atomic64_read(&d->mapped_pages) * sizeof(struct page);
    return 0;
}

/* The guest controller supplies only an already opened block device.
 * The VMM chooses its independent host upper file, never a shared binding. */
static int attach_upper(struct idax_device *d, const struct idax_attach_upper *arg)
{
    struct idax_view *v;
    struct idax_upper *upper;
    struct fd f;
    dev_t dev;
    if (arg->id >= IDAX_MAX_VIEWS || !(v = d->views[arg->id]))
        return -ENOENT;
    if (v->dying || v->configuring || v->openers || v->upper)
        return -EBUSY;
    f = fdget(arg->fd);
    if (fd_empty(f))
        return -EBADF;
    if (!S_ISBLK(file_inode(fd_file(f))->i_mode) ||
        !(fd_file(f)->f_mode & FMODE_WRITE)) {
        fdput(f);
        return -EINVAL;
    }
    dev = file_inode(fd_file(f))->i_rdev;
    fdput(f);
    /* Forbid loops through any logical idax view. */
    if (MAJOR(dev) == d->major)
        return -EINVAL;
    /* bdev open takes disk->open_mutex; our own open callback takes d->lock.
     * Pin the view state, then drop the control lock before opening backing. */
    v->configuring = true;
    mutex_unlock(&d->lock);
    upper = idax_upper_open(dev, v->length >> PAGE_SHIFT);
    mutex_lock(&d->lock);
    v->configuring = false;
    if (IS_ERR(upper))
        return PTR_ERR(upper);
    v->upper = upper;
    upper->fault_gate = &v->fault_gate;
    upper->view = v;
    set_disk_ro(v->disk, false);
    return 0;
}

static int page_status(struct idax_device *d, struct idax_page_status *arg)
{
    struct idax_view *v;
    if (arg->id >= IDAX_MAX_VIEWS || !(v = d->views[arg->id]))
        return -ENOENT;
    if (v->dying || v->configuring)
        return -EBUSY;
    if (arg->logical >= v->length || !PAGE_ALIGNED(arg->logical))
        return -ERANGE;
    *arg = (struct idax_page_status) {
        .id = arg->id, .logical = arg->logical, .upper_offset = U64_MAX,
    };
    if (v->upper)
        idax_upper_status(v->upper, arg);
    return 0;
}

static noinline int prepare_pool_ioctl(struct idax_device *d, void __user *arg, bool cancel)
{
    struct idax_pool_prepare prep;
    int ret;

    if (copy_from_user(&prep, arg, sizeof(prep)))
        return -EFAULT;
    ret = idax_pool_prepare(d, &prep, cancel);
    if (!ret && copy_to_user(arg, &prep, sizeof(prep)))
        ret = -EFAULT;
    return ret;
}

static noinline int transition_stats_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_transition_stats s;
    struct idax_upper *u;
    u32 id;
    if (copy_from_user(&s, arg, sizeof(s)))
        return -EFAULT;
    if (s.reserved || s.id >= IDAX_MAX_VIEWS || !d->views[s.id] ||
        !(u = d->views[s.id]->upper))
        return -EINVAL;
    id = s.id;
    down_read(&u->lock);
    s = u->transition;
    s.id = id;
    s.pending = u->prepared_count;
    up_read(&u->lock);
    return copy_to_user(arg, &s, sizeof(s)) ? -EFAULT : 0;
}

static noinline int pool_stats_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_pool_stats stats = {
        .acquired = atomic64_read(&d->pool_acquired),
        .scanned = atomic64_read(&d->pool_scanned),
        .released = atomic64_read(&d->pool_released),
        .pending = atomic64_read(&d->pool_pending),
        .holds = atomic64_read(&d->pool_holds),
    };
    return copy_to_user(arg, &stats, sizeof(stats)) ? -EFAULT : 0;
}

static long control_ioctl(struct file *file, unsigned int cmd, unsigned long value)
{
    struct idax_device *d = container_of(file->private_data, struct idax_device, misc);
    void __user *arg = (void __user *)value;
    struct idax_create create;
    struct idax_inspect stats;
    struct idax_attach_upper upper;
    struct idax_page_status page;
    struct idax_resident resident;
    struct idax_cache_stats cache;
    struct idax_access_stats access;
    struct idax_reclaim_stats reclaim;
    struct idax_writeback_stats wb;
    u32 id;
    int ret = -ENOTTY;
    if (!capable(CAP_SYS_ADMIN))
        return -EPERM;
    if (cmd == IDAX_NATIVE_BLOCK_ROOT)
        return idax_native_block_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_CATALOG || cmd == IDAX_NATIVE_CHANGES || cmd == IDAX_NATIVE_CATALOG_STATE)
        return idax_native_catalog_ioctl(d, cmd, arg);
    if (cmd == IDAX_NATIVE_DEVICE_RANGES)
        return idax_device_ranges_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_INSTALL)
        return idax_native_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_RANGES)
        return idax_native_ranges_ioctl(arg);
    if (cmd == IDAX_NATIVE_DUMP)
        return idax_native_dump_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_CATALOG_RANGES)
        return idax_native_catalog_ranges_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_CATALOG_HANDOFF)
        return idax_native_catalog_handoff_ioctl(d, arg);
    if (cmd == IDAX_LIGHTWEIGHT_STATS)
        return idax_lightweight_stats_ioctl(d, arg);
    if (cmd == IDAX_TAIL_STATS)
        return idax_tail_stats_ioctl(arg);
    if (cmd == IDAX_NATIVE_READ_STATS)
        return idax_native_read_stats_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_MAPPING_STATS)
        return idax_native_mapping_stats_ioctl(d, arg);
    if (cmd == IDAX_NATIVE_PROFILE)
        return idax_native_profile_ioctl(arg);
    if (cmd == IDAX_NATIVE_HANDOFF_PROFILE)
        return idax_native_handoff_profile_ioctl(arg);
    if (cmd == IDAX_NATIVE_STATUS) {
        struct idax_native_status a;
        struct file *target;
        if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
        if (a.reserved) return -EINVAL;
        target = fget(a.fd);
        if (!target) return -EBADF;
        xa_lock_irq(&target->f_mapping->i_pages);
        a.shared_pages = target->f_mapping->nr_shared;
        a.private_pages = target->f_mapping->nrpages;
        xa_unlock_irq(&target->f_mapping->i_pages);
        fput(target);
        return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
    }
    if (cmd == IDAX_READY_PAGE)
        return idax_ready_ioctl(d, arg);
    if (cmd == IDAX_CHECKPOINT_STATS) {
        struct idax_checkpoint_stats a;
        struct idax_view *v;
        if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
        mutex_lock(&d->lock);
        if (a.id >= IDAX_MAX_VIEWS || !(v = d->views[a.id])) { mutex_unlock(&d->lock); return -ENOENT; }
        a.retired_bytes = v->retired_bytes;
        a.retire_ns = READ_ONCE(v->retire_ns);
        a.retired_epochs = READ_ONCE(v->retired_view) ? 1 : 0;
        a.tail_pages = v->tail_pages;
        a.tail_chunks = v->tail_chunks;
        mutex_unlock(&d->lock);
        return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
    }
    if ((_IOC_NR(cmd) >= 6 && _IOC_NR(cmd) <= 12) || cmd == IDAX_RECEIPTS || (_IOC_NR(cmd) >= 20 && _IOC_NR(cmd) <= 22) || cmd == IDAX_PREPARE_RANGES || cmd == IDAX_PREPARE_MEMORY || cmd == IDAX_DURABLE_ACK || cmd == IDAX_DUMP_MEMORY || cmd == IDAX_MEMORY_MEMBERS || cmd == IDAX_MEMORY_BLOCKS || cmd == IDAX_FROZEN_BLOCKS)
        return idax_checkpoint_ioctl(d, cmd, arg);
    mutex_lock(&d->lock);
    switch (cmd) {
    case IDAX_MEMMAP_STATS: {
        struct idax_memmap_stats stats = {
            .capacity = d->capacity,
            .registered_pages = atomic64_read(&d->mapped_pages),
            .page_sizeof = sizeof(struct page),
            .metadata_bytes = atomic64_read(&d->mapped_pages) * sizeof(struct page),
            .regions = d->lazy_memmap ? atomic64_read(&d->page_map_misses) : 1,
            .registration_ns = atomic64_read(&d->page_map_ns),
        };
        ret = copy_to_user(arg, &stats, sizeof(stats)) ? -EFAULT : 0;
        break;
    }
    case IDAX_MMAP_STATS:
    case IDAX_MMAP_PAGE:
        ret = idax_mmap_ioctl(d, cmd, arg);
        break;
    case IDAX_POOL_STATS:
        ret = pool_stats_ioctl(d, arg);
        break;
    case IDAX_FILE_STATS: {
        struct idax_file_stats stats;
        struct idax_upper *u;
        u32 id;
        ret = -EFAULT;
        if (copy_from_user(&stats, arg, sizeof(stats)))
            break;
        ret = -EINVAL;
        if (stats.reserved || stats.id >= IDAX_MAX_VIEWS || !d->views[stats.id] ||
            !(u = d->views[stats.id]->upper))
            break;
        id = stats.id;
        mutex_lock(&u->mapping_lock);
        down_read(&u->lock);
        stats = u->file_stats;
        stats.id = id;
        stats.mappings = u->mapping_count;
        up_read(&u->lock);
        mutex_unlock(&u->mapping_lock);
        ret = copy_to_user(arg, &stats, sizeof(stats)) ? -EFAULT : 0;
        break;
    }
    case IDAX_TRANSITION_STATS:
        ret = transition_stats_ioctl(d, arg);
        break;
    case IDAX_PREPARE_POOL:
    case IDAX_CANCEL_POOL:
        ret = prepare_pool_ioctl(d, arg, cmd == IDAX_CANCEL_POOL);
        break;
    case IDAX_ATTACH_POOL: {
        struct idax_pool_attach pool;
        ret = copy_from_user(&pool, arg, sizeof(pool)) ? -EFAULT : idax_pool_attach(d, &pool);
        break;
    }
    case IDAX_WRITEBACK_STATS:
        ret = -EFAULT;
        if (copy_from_user(&wb, arg, sizeof(wb)))
            break;
        ret = -EINVAL;
        if (wb.id < IDAX_MAX_VIEWS && d->views[wb.id] && d->views[wb.id]->upper) {
            idax_upper_writeback_stats(d->views[wb.id]->upper, &wb);
            ret = copy_to_user(arg, &wb, sizeof(wb)) ? -EFAULT : 0;
        }
        break;
    case IDAX_RECLAIM_STATS:
        ret = -EFAULT;
        if (copy_from_user(&reclaim, arg, sizeof(reclaim)))
            break;
        ret = -EINVAL;
        if (reclaim.id < IDAX_MAX_VIEWS && d->views[reclaim.id] &&
            d->views[reclaim.id]->upper) {
            idax_upper_reclaim_stats(d->views[reclaim.id]->upper, &reclaim);
            ret = copy_to_user(arg, &reclaim, sizeof(reclaim)) ? -EFAULT : 0;
        }
        break;
    case IDAX_ACCESS_STATS:
        ret = -EFAULT;
        if (copy_from_user(&access, arg, sizeof(access)))
            break;
        ret = -EINVAL;
        if (access.id < IDAX_MAX_VIEWS && d->views[access.id] &&
            d->views[access.id]->upper) {
            struct idax_access_counters counters;
            idax_upper_access_counters(d->views[access.id]->upper, &counters);
            access = (struct idax_access_stats) {
                .id = access.id,
                .read_bytes = counters.read_bytes,
                .cached_calls = counters.cached_calls,
                .upper_read_locks = counters.upper_read_locks,
                .range_read_locks = counters.range_read_locks,
                .page_locks = counters.page_locks,
                .private_pages = counters.private_pages,
                .shared_bytes = counters.shared_bytes,
                .copy_calls = counters.copy_calls,
                .snapshot_bytes = counters.snapshot_bytes,
                .nofault_short = counters.nofault_short,
            };
            ret = copy_to_user(arg, &access, sizeof(access)) ? -EFAULT : 0;
        }
        break;
    case IDAX_CACHE_STATS:
        ret = -EFAULT;
        if (copy_from_user(&cache, arg, sizeof(cache)))
            break;
        ret = -EINVAL;
        if (cache.id < IDAX_MAX_VIEWS && d->views[cache.id] &&
            d->views[cache.id]->upper) {
            idax_upper_cache_stats(d->views[cache.id]->upper, &cache);
            ret = copy_to_user(arg, &cache, sizeof(cache)) ? -EFAULT : 0;
        }
        break;
    case IDAX_RESIDENT:
        ret = -EFAULT;
        if (copy_from_user(&resident, arg, sizeof(resident)))
            break;
        ret = -EINVAL;
        if (resident.id < IDAX_MAX_VIEWS && d->views[resident.id]) {
            struct idax_view *v = d->views[resident.id];
            if (!v->openers && !v->configuring && v->upper)
                ret = idax_upper_resident(v->upper, resident.capacity);
        }
        break;
    case IDAX_ATTACH_UPPER:
        ret = copy_from_user(&upper, arg, sizeof(upper)) ? -EFAULT : attach_upper(d, &upper);
        break;
    case IDAX_PAGE_STATUS:
        ret = -EFAULT;
        if (copy_from_user(&page, arg, sizeof(page)))
            break;
        ret = page_status(d, &page);
        if (!ret && copy_to_user(arg, &page, sizeof(page)))
            ret = -EFAULT;
        break;
    case IDAX_CREATE:
    case IDAX_CREATE_RANGES:
        ret = -EFAULT;
        if (copy_from_user(&create, arg, sizeof(create)))
            break;
        ret = create_view(d, &create, cmd == IDAX_CREATE_RANGES);
        if (!ret && copy_to_user(arg, &create, sizeof(create))) {
            destroy_view(d, create.id);
            ret = -EFAULT;
        }
        break;
    case IDAX_DESTROY:
        ret = copy_from_user(&id, arg, sizeof(id)) ? -EFAULT : destroy_view(d, id);
        break;
    case IDAX_INSPECT:
        ret = -EFAULT;
        if (copy_from_user(&stats, arg, sizeof(stats)))
            break;
        ret = inspect(d, &stats);
        if (!ret && copy_to_user(arg, &stats, sizeof(stats)))
            ret = -EFAULT;
        break;
    }
    mutex_unlock(&d->lock);
    return ret;
}
static const struct file_operations control_fops = {
    .owner = THIS_MODULE, .unlocked_ioctl = control_ioctl, .llseek = noop_llseek,
};

static irqreturn_t idax_native_interrupt(int irq, void *opaque)
{
    struct idax_device *d = opaque;
    if (!d->native_msi) {
        u64 completed = readq(d->control + IDAX_REG_COMPLETE);
        if (!completed) return IRQ_NONE;
        writeq(completed, d->control + IDAX_REG_COMPLETE);
    }
    wake_up_all(&d->native_map_wait);
    schedule_work(&d->native_complete_work);
    return IRQ_HANDLED;
}

static void idax_free_irq_vectors(void *opaque)
{
    pci_free_irq_vectors(opaque);
}

static int idax_probe(struct pci_dev *pci, const struct pci_device_id *id)
{
    struct idax_device *d;
    int ret = pcim_enable_device(pci);
    if (ret)
        return ret;
    ret = pci_request_regions(pci, "idax");
    if (ret)
        return ret;
    d = devm_kzalloc(&pci->dev, sizeof(*d), GFP_KERNEL);
    if (!d) {
        ret = -ENOMEM;
        goto release_regions;
    }
    d->pci = pci;
    pci_set_master(pci);
    atomic64_set(&d->pool_acquired, 0);
    atomic64_set(&d->pool_scanned, 0);
    atomic64_set(&d->pool_released, 0);
    atomic64_set(&d->pool_pending, 0);
    atomic64_set(&d->pool_holds, 0);
    mutex_init(&d->lock);
    mutex_init(&d->native_map_lock);
    ret = idax_native_windows_init(d);
    if (ret) goto release_regions;
    idax_native_requests_init(d);
    mutex_init(&d->page_map_lock);
    xa_init(&d->page_maps);
    d->lazy_memmap = lazy_memmap;
    d->control = pcim_iomap(pci, 0, 0);
    if (!d->control || readq(d->control + IDAX_REG_VERSION) != IDAX_VERSION) {
        ret = -ENODEV;
        goto release_regions;
    }
    /* MSI needs no device-register read/ack on the completion path. */
    {
        u8 pin;
        pci_read_config_byte(pci, PCI_INTERRUPT_PIN, &pin);
        if (!pin) { ret = -ENODEV; goto release_regions; }
        {
            ret = pci_alloc_irq_vectors(pci, 1, 1, PCI_IRQ_MSI | PCI_IRQ_INTX);
            if (ret < 0) goto release_regions;
            ret = devm_add_action_or_reset(&pci->dev, idax_free_irq_vectors, pci);
            if (ret) goto release_regions;
            d->native_msi = pci->msi_enabled;
            ret = devm_request_irq(&pci->dev, pci_irq_vector(pci, 0), idax_native_interrupt,
                d->native_msi ? 0 : IRQF_SHARED, "idax-native", d);
            if (ret) goto release_regions;
            d->native_irq = true;
        }
    }
    d->physical = pci_resource_start(pci, 2);
    d->capacity = pci_resource_len(pci, 2);
    if (d->capacity != readq(d->control + IDAX_REG_CAPACITY) ||
        d->capacity < IDAX_CAPACITY || d->capacity > (128ULL << 30) ||
        !is_power_of_2(d->capacity) || !IS_ALIGNED(d->physical, SZ_2M) ||
        (d->capacity > IDAX_CAPACITY && !lazy_memmap)) {
        ret = -EINVAL;
        goto release_regions;
    }
    d->pgmap.range.start = d->physical;
    d->pgmap.range.end = d->physical + d->capacity - 1;
    d->pgmap.nr_range = 1;
    d->pgmap.type = MEMORY_DEVICE_FS_DAX;
    d->pgmap.owner = d;
    d->address = lazy_memmap ? __va(d->physical) : devm_memremap_pages(&pci->dev, &d->pgmap);
    if (IS_ERR(d->address)) {
        ret = PTR_ERR(d->address);
        goto release_regions;
    }
    atomic64_set(&d->mapped_pages, lazy_memmap ? 0 : d->capacity >> PAGE_SHIFT);
    d->major = register_blkdev(0, "idax");
    if (d->major < 0) {
        ret = d->major;
        goto release_regions;
    }
    d->misc = (struct miscdevice) {
        .minor = MISC_DYNAMIC_MINOR, .name = "idax-control",
        .fops = &control_fops, .mode = 0600,
    };
    ret = misc_register(&d->misc);
    if (ret) {
        unregister_blkdev(d->major, "idax");
        goto release_regions;
    }
    pci_set_drvdata(pci, d);
    dev_info(&pci->dev, "idax: %llu bytes at %#llx; immutable views ready\n",
             d->capacity, d->physical);
    return 0;
release_regions:
    pci_release_regions(pci);
    return ret;
}
static const struct pci_device_id idax_ids[] = {
    { PCI_DEVICE(IDAX_VENDOR, IDAX_DEVICE) }, { }
};
static struct pci_driver idax_driver = {
    .name = "incremental-dax", .id_table = idax_ids, .probe = idax_probe,
};
builtin_pci_driver(idax_driver);
MODULE_LICENSE("GPL");
