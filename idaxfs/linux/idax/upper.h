/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_UPPER_H
#define IDAX_UPPER_H
#include <linux/blkdev.h>
#include <linux/mutex.h>
#include <linux/xarray.h>
#include <linux/workqueue.h>
#include <linux/rwsem.h>
#include "uapi.h"

/* A private page has one owner, outside every inode's DAX entry array.
 * The index lives for the view's lifetime, as in A5's unsealed write layer. */
struct idax_upper {
    struct file *file;
    struct block_device *bdev;
    struct mutex lock;
    struct xarray pages; /* XA_MARK_0 is the resident dirty set */
    unsigned long writeback_cursor;
    struct mutex writeback_lock;
    struct rw_semaphore *fault_gate; /* view lifetime, excludes PTE insertion */
    struct mutex mapping_lock;
    struct list_head mappings;
    bool mapping_frozen;
    struct delayed_work writeback;
    bool resident; /* logical OverlayBD device, delayed ordinary writes */
    u64 count, capacity, cow_bytes, write_bytes, read_bytes, flushes;
    bool quiesced; /* all file PTEs revoked, application writers stopped */
    int error;
};
typedef int (*idax_lower_read)(void *context, u64 offset, void *buffer, size_t size);

struct idax_upper *idax_upper_open(dev_t dev, u64 max_pages);
void idax_upper_close(struct idax_upper *upper);
void idax_upper_detach(struct idax_upper *upper);
int idax_upper_dump(struct idax_upper *, struct idax_change *, u32 count);
int idax_upper_flush(struct idax_upper *upper);
void idax_upper_quiesce(struct idax_upper *upper, bool quiesced);
/* Returns a referenced canonical RAM page, never a DAX entry. */
int idax_upper_page(struct idax_upper *upper, u64 offset, bool write,
                    struct page **page, idax_lower_read lower, void *context);
/* All byte operations are limited to a single logical 4K page. */
int idax_upper_read(struct idax_upper *upper, u64 offset, void *buffer, size_t size);
ssize_t idax_upper_rw(struct idax_upper *upper, u64 offset, size_t size,
                     struct iov_iter *iter, idax_lower_read lower, void *context);
int idax_upper_write(struct idax_upper *upper, u64 offset, const void *buffer,
                     size_t size, idax_lower_read lower, void *context);
int idax_upper_zero(struct idax_upper *upper, u64 offset, size_t size,
                    idax_lower_read lower, void *context);
void idax_upper_status(struct idax_upper *upper, struct idax_page_status *status);
int idax_upper_resident(struct idax_upper *, u64 capacity);
int idax_upper_receipts(struct idax_upper *, const struct idax_change *, u32 count);
#endif
