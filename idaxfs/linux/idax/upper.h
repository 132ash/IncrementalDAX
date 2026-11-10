/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_UPPER_H
#define IDAX_UPPER_H
#include <linux/blkdev.h>
#include <linux/mutex.h>
#include <linux/xarray.h>
#include <linux/workqueue.h>
#include <linux/rwsem.h>
#include <linux/hashtable.h>
#include <linux/percpu.h>
#include <linux/rbtree.h>
#include "uapi.h"

#define IDAX_CACHE_GATES 16
struct idax_cache_gate {
    struct rw_semaphore lock;
} ____cacheline_aligned_in_smp;
struct idax_access_counters {
    u64 read_bytes, cached_calls, upper_read_locks, range_read_locks;
    u64 page_locks, private_pages, shared_bytes, copy_calls;
    u64 snapshot_bytes, nofault_short;
};
struct dax_write_buffer;

/* The upper owns each private page; registered DAX entries borrow that owner.
 * The private-page index lives for the view's lifetime. */
struct idax_upper {
    struct idax_view *view;
    struct idax_device *pool_dev;
    struct idax_pool_hold *pool_hold;
    u64 pool_binding, pool_generation, pool_start, pool_length;
    struct file *file;
    struct block_device *bdev;
    struct rw_semaphore lock; /* serializes metadata mutations */
    struct idax_cache_gate cache_gates[IDAX_CACHE_GATES];
    struct xarray pages; /* XA_MARK_0: prepared descriptors or resident dirty pages */
    struct list_head resident_pages;
    struct list_head reclaim_pages;
    u64 resident_count, resident_peak, evictions, reloads, pressure_write_pages;
    struct xarray files; /* inode -> 64-slot file-page cache chunks, under lock */
    struct xarray states; /* logical chunk -> stable shared/private state slots */
    u64 cache_generation; /* globally unique hint lifetime, under cache gates */
    struct idax_file_cache *file_hint;
    unsigned int cache_files, cache_file_chunks, cache_state_chunks;
    unsigned long cache_prune_cursor;
    struct list_head cache_retired;
    struct work_struct cache_reclaim;
    bool cache_reclaiming;
    unsigned long writeback_cursor;
    struct mutex writeback_lock;
    struct mutex durability_lock;
    atomic64_t dirty_count;
    struct idax_writeback_stats wb;
    unsigned int wb_source; /* writeback_lock */
    u64 background_rate; /* pages/sec, last completed background batch */
    bool background_pressure; /* dirty high/low-water hysteresis */
    unsigned int background_redirty; /* smoothed percentage, writeback_lock */
    struct rw_semaphore *fault_gate; /* view lifetime, excludes PTE insertion */
    struct mutex mapping_lock;
    struct mutex mapping_reclaim_lock; /* prune/forget only; never a data-path lock */
    struct list_head mappings;
    struct rb_root mapping_order;
    struct rb_node *mapping_rightmost;
    bool lazy_handoff;
    DECLARE_HASHTABLE(mapping_offsets, 16);
    DECLARE_HASHTABLE(mapping_pages, 12);
    spinlock_t candidate_lock;
    struct list_head reclaim_candidates;
    unsigned int candidate_count;
    bool reclaim_overflow;
    bool reclaim_pressure;
    unsigned long reclaim_scan_remaining;
    u64 lazy_pending;
    u64 mapping_count;
    u64 lazy_candidates, lazy_candidate_pages, lazy_scanned;
    u64 lazy_released, lazy_batches, lazy_overflows;
    bool mapping_frozen;
    struct delayed_work writeback;
    bool resident; /* logical OverlayBD device, delayed ordinary writes */
    u64 count, prepared_count, capacity, cow_bytes, write_bytes, flushes;
    struct idax_file_stats file_stats;
    struct idax_transition_stats transition; /* upper lock */
    atomic64_t read_bytes;
    struct idax_access_counters __percpu *access_counters;
    u64 durable_bytes; /* completed writes covered by the last device flush */
    bool flush_valid; /* first flush always reaches the device */
    bool quiesced; /* all file PTEs revoked, application writers stopped */
    bool io_frozen; /* filesystem frozen and block queue drained */
    int error;
};
/* Structural changes drain cache readers; hot copies acquire one CPU shard.
 * A complete fresh page can publish under u->lock with release/acquire. */
void idax_upper_lock(struct idax_upper *);
void idax_upper_unlock(struct idax_upper *);
typedef int (*idax_lower_read)(void *context, u64 offset, void *buffer, size_t size);

struct idax_upper *idax_upper_open(dev_t dev, u64 max_pages);
void idax_upper_close(struct idax_upper *upper);
void idax_upper_detach(struct idax_upper *upper);
void idax_upper_reset_registration(struct idax_upper *);
int idax_upper_register(struct idax_upper *, const struct idax_stage_range *, u32, u64 *);
int idax_upper_dump(struct idax_upper *, struct idax_change *, u32 count);
int idax_upper_flush(struct idax_upper *upper);
int idax_upper_memory_dump(struct idax_upper *, struct idax_change *, u32);
int idax_upper_memory_blocks(struct idax_upper *, struct idax_memory_block *, u32, u64 *);
int idax_upper_sync_range(struct idax_upper *, u64, u64, bool);
void idax_upper_quiesce(struct idax_upper *upper, bool quiesced);
/* Returns a referenced canonical RAM page, never a DAX entry. */
int idax_upper_page(struct idax_upper *upper, u64 offset, bool write,
                    struct page **page, idax_lower_read lower, void *context);
/* All byte operations are limited to a single logical 4K page. */
int idax_upper_read(struct idax_upper *upper, u64 offset, void *buffer, size_t size);
ssize_t idax_upper_rw(struct idax_upper *upper, u64 offset, size_t size,
                     struct iov_iter *iter, idax_lower_read lower, void *context,
                     size_t *shared_length, struct address_space *mapping,
                     loff_t file_pos, u64 cookie);
ssize_t idax_upper_cached_rw(struct idax_upper *, struct address_space *,
                            loff_t, size_t, struct iov_iter *, u64, struct dax_write_buffer *);
void idax_upper_forget_files(struct idax_upper *);
void idax_upper_cache_shared(struct idax_upper *, struct address_space *,
                             loff_t, u64, u64, const void *, size_t);
int idax_upper_write(struct idax_upper *upper, u64 offset, const void *buffer,
                     size_t size, idax_lower_read lower, void *context);
ssize_t idax_upper_write_mapped(struct idax_upper *, u64, const void *, size_t,
                               idax_lower_read, void *, struct address_space *,
                               loff_t, u64, struct page **, bool *);
int idax_upper_zero(struct idax_upper *upper, u64 offset, size_t size,
                    idax_lower_read lower, void *context);
void idax_upper_status(struct idax_upper *upper, struct idax_page_status *status);
void idax_upper_cache_stats(struct idax_upper *, struct idax_cache_stats *);
void idax_upper_reclaim_stats(struct idax_upper *, struct idax_reclaim_stats *);
void idax_upper_writeback_stats(struct idax_upper *, struct idax_writeback_stats *);
bool idax_upper_unretain(struct idax_upper *, u64, struct page *);
void idax_upper_retain(struct idax_upper *, u64);
void idax_upper_access_counters(struct idax_upper *, struct idax_access_counters *);
int idax_upper_resident(struct idax_upper *, u64 capacity);
int idax_upper_receipts(struct idax_upper *, const struct idax_change *, u32 count);
bool idax_upper_has_page(struct idax_upper *, u64);
int idax_upper_prepare_slot(struct idax_upper *, u64);
u64 idax_upper_cancel_prepared(struct idax_upper *, u64, u64);
int idax_upper_prepare_mappings(struct idax_upper *, u64, u64);
struct folio *idax_pool_alloc(struct idax_upper *, u64);
extern bool idax_mmap_profile;
int idax_mmap_update(struct idax_upper *, struct address_space *, pgoff_t,
                    unsigned int, struct page **, struct page **);
void idax_mmap_timing(struct idax_upper *, u64, u64);
void idax_pool_close(struct idax_upper *);
#endif
