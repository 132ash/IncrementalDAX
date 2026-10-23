// SPDX-License-Identifier: GPL-2.0-only
/* Full-page COW storage. No ext4, PCI, layer catalog or DAX entry knowledge. */
#include <linux/bio.h>
#include <linux/file.h>
#include <linux/pagemap.h>
#include <linux/uio.h>
#include <linux/sort.h>
#include "upper.h"

struct private_page {
    struct folio *folio;
    u64 offset;
    bool mapped_writable;
};

static int write_page(struct idax_upper *u, struct private_page *p,
                      struct folio *folio)
{
    struct bio *bio = bio_alloc(u->bdev, 1, REQ_OP_WRITE | REQ_SYNC, GFP_NOIO);
    int ret;
    bio->bi_iter.bi_sector = p->offset >> 9;
    __bio_add_page(bio, folio_page(folio, 0), PAGE_SIZE, 0);
    ret = submit_bio_wait(bio);
    bio_put(bio);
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
    mutex_lock(&u->lock);
    u->quiesced = quiesced;
    mutex_unlock(&u->lock);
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
        if (p->mapped_writable)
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
        for (j = first; j < i; j++)
            pages[j]->mapped_writable = false;
    }
    kvfree(pages);
    return ret;
}

int idax_upper_flush(struct idax_upper *u)
{
    struct private_page *p;
    unsigned long index;
    int ret;
    mutex_lock(&u->lock);
    ret = u->error;
    if (!ret && u->quiesced) {
        ret = flush_quiesced(u);
        goto flush;
    }
    /* Writable PTEs can dirty again without another fault. Keep this bit
     * until the page is retired; every flush snapshots these pages again.
     * Checkpoint revokes PTEs before calling flush, giving a fixed set. */
    xa_for_each(&u->pages, index, p) {
        struct folio *scratch;
        if (ret || !p->mapped_writable)
            continue;
        scratch = folio_alloc(GFP_NOIO, 0);
        if (!scratch) {
            ret = -ENOMEM;
            break;
        }
        memcpy(folio_address(scratch), folio_address(p->folio), PAGE_SIZE);
        ret = write_page(u, p, scratch);
        folio_put(scratch);
    }
flush:
    if (!ret) {
        ret = blkdev_issue_flush(u->bdev);
        u->flushes++;
        if (ret)
            u->error = ret;
    }
    mutex_unlock(&u->lock);
    return ret;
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
        p->offset = u->count << PAGE_SHIFT;
        /* Reserve before I/O; lock excludes readers until publication. */
        ret = xa_err(xa_store(&u->pages, index, p, GFP_NOIO));
        if (ret) {
            kfree(p);
            goto free_scratch;
        }
    }
    ret = write_page(u, p, scratch);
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
        if (write)
            p->mapped_writable = true;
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
