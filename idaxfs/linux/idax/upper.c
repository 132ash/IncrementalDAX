// SPDX-License-Identifier: GPL-2.0-only
/* Full-page COW storage. No ext4, PCI, layer catalog or DAX entry knowledge. */
#include <linux/bio.h>
#include <linux/file.h>
#include <linux/pagemap.h>
#include <linux/uio.h>
#include <linux/sort.h>
#include "upper.h"
#include "handoff.h"

struct private_page {
    struct folio *folio;
    u64 offset;
    u64 sequence;
    bool dirty;
    bool mapped_writable;
};

static void background_writeback(struct work_struct *work);

static int submit_page(struct idax_upper *u, struct private_page *p,
                      struct folio *folio)
{
    struct bio *bio = bio_alloc(u->bdev, 1, REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
    int ret;
    bio->bi_iter.bi_sector = p->offset >> 9;
    __bio_add_page(bio, folio_page(folio, 0), PAGE_SIZE, 0);
    ret = submit_bio_wait(bio);
    bio_put(bio);
    return ret;
}

static int write_page(struct idax_upper *u, struct private_page *p,
                      struct folio *folio)
{
    int ret = submit_page(u, p, folio);
    if (ret)
        u->error = ret;
    else
        u->write_bytes += PAGE_SIZE;
    return ret;
}

struct idax_upper *idax_upper_open(dev_t dev, u64 max_pages)
{
    struct idax_upper *u = kzalloc(sizeof(*u), GFP_KERNEL);
    int ret;
    if (!u)
        return ERR_PTR(-ENOMEM);
    mutex_init(&u->lock);
    mutex_init(&u->writeback_lock);
    mutex_init(&u->mapping_lock);
    INIT_LIST_HEAD(&u->mappings);
    INIT_DELAYED_WORK(&u->writeback, background_writeback);
    xa_init(&u->pages);
    u->file = bdev_file_open_by_dev(dev, BLK_OPEN_READ | BLK_OPEN_WRITE,
                                   u, NULL);
    if (IS_ERR(u->file)) {
        ret = PTR_ERR(u->file);
        goto fail;
    }
    u->bdev = file_bdev(u->file);
    u->capacity = min_t(u64, bdev_nr_bytes(u->bdev) >> PAGE_SHIFT, max_pages);
    if (!u->capacity || bdev_logical_block_size(u->bdev) > PAGE_SIZE) {
        ret = -EINVAL;
        fput(u->file);
        goto fail;
    }
    return u;
fail:
    kfree(u);
    return ERR_PTR(ret);
}

void idax_upper_close(struct idax_upper *u)
{
    struct private_page *p;
    unsigned long index;
    if (!u)
        return;
    cancel_delayed_work_sync(&u->writeback);
    idax_forget(u);
    xa_for_each(&u->pages, index, p) {
        folio_put(p->folio);
        kfree(p);
    }
    xa_destroy(&u->pages);
    if (u->file)
        fput(u->file);
    kfree(u);
}

/* Quiesced controller only: no data path can use the old block writer again. */
void idax_upper_detach(struct idax_upper *u)
{
    cancel_delayed_work_sync(&u->writeback);
    if (u->file)
        fput(u->file);
    u->file = NULL;
    u->bdev = NULL;
}

int idax_upper_dump(struct idax_upper *u, struct idax_change *out, u32 count)
{
    struct private_page *p;
    unsigned long index;
    u32 n = 0;
    if (count < u->count)
        return -ENOSPC;
    xa_for_each(&u->pages, index, p)
        out[n++] = (struct idax_change) { index << PAGE_SHIFT, p->offset };
    return n;
}

void idax_upper_quiesce(struct idax_upper *u, bool quiesced)
{
    if (!quiesced) {
        mutex_lock(&u->mapping_lock);
        u->mapping_frozen = false;
        mutex_unlock(&u->mapping_lock);
    }
    mutex_lock(&u->lock);
    u->quiesced = quiesced;
    mutex_unlock(&u->lock);
    if (u->resident && !quiesced)
        schedule_delayed_work(&u->writeback, msecs_to_jiffies(100));
}

static int by_offset(const void *a, const void *b)
{
    const struct private_page *x = *(const struct private_page **)a;
    const struct private_page *y = *(const struct private_page **)b;
    return (x->offset > y->offset) - (x->offset < y->offset);
}

/* Only after PTE revocation: canonical pages cannot change behind our lock.
 * Submit contiguous physical runs together and clear the mmap write marker
 * after success. A later mmap write fault will set it again after an abort. */
static int flush_quiesced(struct idax_upper *u)
{
    struct private_page **pages, *p;
    unsigned long index;
    unsigned int count = 0, i = 0;
    int ret = 0;
    pages = kvmalloc_array(u->count, sizeof(*pages), GFP_NOIO);
    if (!pages)
        return -ENOMEM;
    xa_for_each(&u->pages, index, p)
        if (p->mapped_writable || p->dirty)
            pages[count++] = p;
    sort(pages, count, sizeof(*pages), by_offset, NULL);
    while (i < count) {
        unsigned int first = i, j;
        struct bio *bio = bio_alloc(u->bdev, min_t(unsigned int, count - i, 64),
                                    REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
        bio->bi_iter.bi_sector = pages[i]->offset >> 9;
        do {
            if (bio_add_page(bio, folio_page(pages[i]->folio, 0), PAGE_SIZE, 0)
                    != PAGE_SIZE)
                break;
            i++;
        } while (i < count && i - first < 64 &&
                 pages[i]->offset == pages[i - 1]->offset + PAGE_SIZE);
        ret = submit_bio_wait(bio);
        bio_put(bio);
        if (ret) {
            u->error = ret;
            break;
        }
        u->write_bytes += (i - first) * PAGE_SIZE;
        for (j = first; j < i; j++) {
            pages[j]->mapped_writable = pages[j]->dirty = false;
            if (u->resident)
                xa_clear_mark(&u->pages, pages[j]->offset >> PAGE_SHIFT, XA_MARK_0);
        }
    }
    kvfree(pages);
    return ret;
}

/* Caller holds writeback_lock, so an older I/O cannot overwrite a newer one.
 * PTE insertion is excluded only during snapshotting, never during I/O. */
static int flush_resident(struct idax_upper *u, unsigned int budget)
{
    struct folio *scratch;
    struct private_page *p;
    unsigned long index = budget == 64 ? u->writeback_cursor : 0;
    unsigned int count = 0;
    int ret = 0;
    scratch = folio_alloc(GFP_NOIO, 0);
    if (!scratch)
        return -ENOMEM;
    mutex_lock(&u->lock);
    while (!(ret = u->error) &&
           (p = xa_find(&u->pages, &index, ULONG_MAX, XA_MARK_0))) {
        u64 sequence;
        index++;
        if (!p->dirty)
            continue;
        /* Faults take gate -> page lock. Never invert that order. Pages live
         * until epoch retirement, which drains this worker before freeing. */
        mutex_unlock(&u->lock);
        down_write(u->fault_gate);
        idax_wrprotect(u, folio_page(p->folio, 0));
        mutex_lock(&u->lock);
        memcpy(folio_address(scratch), folio_address(p->folio), PAGE_SIZE);
        sequence = p->sequence;
        p->mapped_writable = false;
        mutex_unlock(&u->lock);
        up_write(u->fault_gate);
        ret = submit_page(u, p, scratch);
        mutex_lock(&u->lock);
        if (ret)
            u->error = ret;
        else {
            u->write_bytes += PAGE_SIZE;
            if (p->sequence == sequence) {
                p->dirty = false;
                xa_clear_mark(&u->pages, index - 1, XA_MARK_0);
            }
        }
        if (ret || ++count == budget)
            break;
    }
    if (budget == 64)
        u->writeback_cursor = count == budget ? index : 0;
    mutex_unlock(&u->lock);
    folio_put(scratch);
    return ret;
}

int idax_upper_flush(struct idax_upper *u)
{
    struct private_page *p;
    unsigned long index;
    int ret;
    mutex_lock(&u->writeback_lock);
    mutex_lock(&u->lock);
    ret = u->error;
    if (ret)
        goto out;
    if (u->quiesced)
        ret = flush_quiesced(u);
    else if (u->resident) {
        mutex_unlock(&u->lock);
        ret = flush_resident(u, UINT_MAX);
        mutex_lock(&u->lock);
    } else {
        /* Preserve the legacy A9-A13 synchronous mode. */
        xa_for_each(&u->pages, index, p) {
            struct folio *scratch;
            if (ret || !p->mapped_writable)
                continue;
            scratch = folio_alloc(GFP_NOIO, 0);
            if (!scratch) { ret = -ENOMEM; break; }
            memcpy(folio_address(scratch), folio_address(p->folio), PAGE_SIZE);
            ret = write_page(u, p, scratch);
            folio_put(scratch);
        }
    }
    if (!ret) {
        ret = blkdev_issue_flush(u->bdev);
        u->flushes++;
        if (ret)
            u->error = ret;
    }
out:
    mutex_unlock(&u->lock);
    mutex_unlock(&u->writeback_lock);
    return ret;
}

/* At most 64 pages and one scratch page per timer pass; fsync drains the rest.
 * Clean mmap pages stay resident and become dirty again on their next fault. */
static void background_writeback(struct work_struct *work)
{
    struct idax_upper *u = container_of(to_delayed_work(work), struct idax_upper, writeback);
    mutex_lock(&u->writeback_lock);
    if (!READ_ONCE(u->quiesced))
        flush_resident(u, 64);
    mutex_unlock(&u->writeback_lock);
    if (!READ_ONCE(u->quiesced))
        schedule_delayed_work(&u->writeback, msecs_to_jiffies(100));
}

int idax_upper_resident(struct idax_upper *u, u64 capacity)
{
    if (!capacity || capacity > u->capacity || u->count)
        return -EINVAL;
    u->capacity = capacity;
    u->resident = true;
    schedule_delayed_work(&u->writeback, msecs_to_jiffies(100));
    return 0;
}

/* Trusted controller supplies the final OverlayBD locations while detached.
 * Validate the complete logical set before modifying any expected offset. */
int idax_upper_receipts(struct idax_upper *u, const struct idax_change *in, u32 count)
{
    struct private_page *p;
    unsigned long index;
    u32 n = 0;
    if (!u->resident || u->file || count != u->count)
        return -EINVAL;
    xa_for_each(&u->pages, index, p) {
        if (in[n].logical != (index << PAGE_SHIFT) ||
            (in[n].offset != U64_MAX && !PAGE_ALIGNED(in[n].offset)))
            return -EINVAL;
        n++;
    }
    n = 0;
    xa_for_each(&u->pages, index, p)
        p->offset = in[n++].offset;
    return 0;
}

/* Publish only a complete, successfully written page. User input is staged
 * before taking the lock; rewrites leave the canonical page intact on error.
 * Media errors poison the upper: a failed in-place write may have reached disk. */
static int update(struct idax_upper *u, u64 offset, size_t size,
                  const void *buffer, idax_lower_read lower, void *context)
{
    unsigned long index = offset >> PAGE_SHIFT;
    unsigned int within = offset_in_page(offset);
    struct private_page *p = xa_load(&u->pages, index);
    struct folio *scratch;
    void *bytes;
    bool fresh = !p;
    int ret;

    if (u->error)
        return u->error;
    if (fresh && u->count == u->capacity)
        return -ENOSPC;
    scratch = folio_alloc(GFP_NOIO | __GFP_ZERO, 0);
    if (!scratch)
        return -ENOMEM;
    bytes = folio_address(scratch);
    if (within || size != PAGE_SIZE) {
        if (p)
            memcpy(bytes, folio_address(p->folio), PAGE_SIZE);
        else {
            ret = lower(context, offset & PAGE_MASK, bytes, PAGE_SIZE);
            if (ret)
                goto free_scratch;
            u->cow_bytes += PAGE_SIZE;
        }
    }
    if (buffer)
        memcpy(bytes + within, buffer, size);
    else
        memset(bytes + within, 0, size);
    if (fresh) {
        p = kzalloc(sizeof(*p), GFP_NOIO);
        if (!p) {
            ret = -ENOMEM;
            goto free_scratch;
        }
        p->offset = u->resident ? offset & PAGE_MASK : u->count << PAGE_SHIFT;
        /* Reserve before I/O; lock excludes readers until publication. */
        ret = xa_err(xa_store(&u->pages, index, p, GFP_NOIO));
        if (ret) {
            kfree(p);
            goto free_scratch;
        }
    }
    ret = u->resident ? 0 : write_page(u, p, scratch);
    if (ret) {
        u->error = ret;
        if (fresh) {
            xa_erase(&u->pages, index);
            kfree(p);
        }
        goto free_scratch;
    }
    if (fresh) {
        p->folio = scratch;
        u->count++;
    } else {
        memcpy(folio_address(p->folio), bytes, PAGE_SIZE);
        folio_put(scratch);
    }
    p->sequence++;
    p->dirty = u->resident;
    if (u->resident)
        xa_set_mark(&u->pages, index, XA_MARK_0);
    return 0;
free_scratch:
    folio_put(scratch);
    return ret;
}

int idax_upper_page(struct idax_upper *u, u64 offset, bool write,
                    struct page **page, idax_lower_read lower, void *context)
{
    struct private_page *p;
    int ret;
    mutex_lock(&u->lock);
    ret = u->error;
    p = xa_load(&u->pages, offset >> PAGE_SHIFT);
    if (!ret && !p && write) {
        /* A zero-length update preserves and writes the entire old page. */
        ret = update(u, offset, 0, NULL, lower, context);
        p = xa_load(&u->pages, offset >> PAGE_SHIFT);
    }
    if (!ret && !p)
        ret = -ENODATA;
    if (!ret) {
        if (write) {
            p->mapped_writable = true;
            if (u->resident) {
                p->dirty = true;
                p->sequence++;
                xa_set_mark(&u->pages, offset >> PAGE_SHIFT, XA_MARK_0);
            }
        }
        *page = folio_page(p->folio, 0);
        get_page(*page);
    }
    mutex_unlock(&u->lock);
    return ret;
}

int idax_upper_read(struct idax_upper *u, u64 offset, void *buffer, size_t size)
{
    struct private_page *p;
    int ret;
    mutex_lock(&u->lock);
    p = xa_load(&u->pages, offset >> PAGE_SHIFT);
    ret = u->error ?: (p ? 0 : -ENODATA);
    if (!ret) {
        memcpy(buffer, folio_address(p->folio) + offset_in_page(offset), size);
        u->read_bytes += size;
    }
    mutex_unlock(&u->lock);
    return ret;
}

ssize_t idax_upper_rw(struct idax_upper *u, u64 offset, size_t size,
                     struct iov_iter *iter, idax_lower_read lower, void *context)
{
    struct private_page *p;
    void *buffer;
    size_t copied;
    int ret;

    /* User faults can acquire mmap/invalidate locks. Never copy user memory
     * with u->lock held: truncate takes invalidate_lock before u->lock. */
    if (iov_iter_rw(iter) == WRITE) {
        buffer = kmalloc(size, GFP_NOIO);
        if (!buffer)
            return -ENOMEM;
        copied = copy_from_iter(buffer, size, iter);
        if (!copied) {
            kfree(buffer);
            return -EFAULT;
        }
        mutex_lock(&u->lock);
        ret = update(u, offset, copied, buffer, lower, context);
        mutex_unlock(&u->lock);
        kfree(buffer);
        if (ret)
            iov_iter_revert(iter, copied);
        return ret ? ret : copied;
    }

    mutex_lock(&u->lock);
    p = xa_load(&u->pages, offset >> PAGE_SHIFT);
    ret = u->error ?: (p ? 0 : -ENODATA);
    if (ret) {
        mutex_unlock(&u->lock);
        return ret;
    }
    buffer = kmalloc(size, GFP_NOIO);
    if (!buffer) {
        mutex_unlock(&u->lock);
        return -ENOMEM;
    }
    memcpy(buffer, folio_address(p->folio) + offset_in_page(offset), size);
    mutex_unlock(&u->lock);
    copied = copy_to_iter(buffer, size, iter);
    kfree(buffer);
    mutex_lock(&u->lock);
    u->read_bytes += copied;
    mutex_unlock(&u->lock);
    return copied;
}

int idax_upper_write(struct idax_upper *u, u64 offset, const void *buffer,
                     size_t size, idax_lower_read lower, void *context)
{
    int ret;
    mutex_lock(&u->lock);
    ret = update(u, offset, size, buffer, lower, context);
    mutex_unlock(&u->lock);
    return ret;
}

int idax_upper_zero(struct idax_upper *u, u64 offset, size_t size,
                    idax_lower_read lower, void *context)
{
    return idax_upper_write(u, offset, NULL, size, lower, context);
}

void idax_upper_status(struct idax_upper *u, struct idax_page_status *s)
{
    struct private_page *p;
    mutex_lock(&u->lock);
    p = xa_load(&u->pages, s->logical >> PAGE_SHIFT);
    s->state = p ? 1 : 0;
    s->upper_offset = p ? p->offset : U64_MAX;
    s->private_pages = u->count;
    s->capacity_pages = u->capacity;
    s->cow_bytes = u->cow_bytes;
    s->write_bytes = u->write_bytes;
    s->read_bytes = u->read_bytes;
    s->flushes = u->flushes;
    s->error = u->error;
    mutex_unlock(&u->lock);
}
