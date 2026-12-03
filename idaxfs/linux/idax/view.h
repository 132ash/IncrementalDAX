/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_VIEW_H
#define IDAX_VIEW_H
#include <linux/blkdev.h>
#include <linux/dax.h>
#include <linux/memremap.h>
#include <linux/miscdevice.h>
#include <linux/pci.h>
#include <linux/workqueue.h>
#include <linux/wait.h>
#include "upper.h"
#include "uapi.h"

struct idax_map_chunk {
    refcount_t refs;
    u64 members;
    struct idax_extent pages[64];
};
struct idax_device;
struct native_source;
/* One device reference per live binding, counted locally in logical pages.
 * Cached immutable metadata avoids MMIO for every page in a sealed layer. */
struct idax_binding_usage {
    u64 pages, generation, start, length, layer, file_offset, source_generation;
};
struct idax_view {
    struct idax_device *dev;
    struct gendisk *disk;
    struct dax_device *dax;
    struct idax_extent *extents;
    /* Sparse replacements over the immutable initial extent array. Replaced
     * only while quiesced; READY may add a previously unavailable page. */
    struct xarray ready_pages;
    struct xarray chunks;
    struct idax_binding_usage *bindings;
    u64 length, generation;
    unsigned int count, openers;
    bool dying, configuring, paused;
    unsigned int checkpoint_state;
    u64 checkpoint_generation, scanned_inodes;
    u64 memory_generation;
    struct file *checkpoint_mount;
    struct idax_upper *upper;
    struct mutex upper_lifetime; /* close notification versus epoch replacement */
    struct idax_upper *retired_upper;
    struct idax_view *candidate, *retired_view;
    DECLARE_BITMAP(pending_bindings, 1024);
    u64 staged_revision, registered_pages, retired_bytes, retire_ns, tail_pages, tail_chunks;
    struct work_struct retire_work;
    struct rw_semaphore fault_gate;
    struct task_struct *installer;
    struct workqueue_struct *io_queue;
    atomic64_t dax_calls, bio_bytes;
    spinlock_t mmap_stats_lock;
    struct idax_mmap_stats mmap_stats;
    DECLARE_HASHTABLE(mmap_records, 10);
};
struct idax_device {
    struct pci_dev *pci;
    void __iomem *control;
    void *address;
    u64 physical, capacity;
    struct dev_pagemap pgmap;
    struct xarray page_maps;
    struct mutex page_map_lock;
    struct workqueue_struct *native_retire_queue;
    struct mutex native_map_lock;
    struct mutex window_lock;
    struct gen_pool *window_pool;
    __le64 *window_request;
    dma_addr_t window_request_dma;
    u64 window_reserved, window_sequence, window_maps, window_unmaps;
    u64 window_bytes, window_fallbacks;
    __le64 *native_requests;
    dma_addr_t native_requests_dma;
    wait_queue_head_t native_map_wait;
    struct work_struct native_complete_work;
    struct native_source *native_request_sources[2];
    unsigned int native_request_users[2];
    u64 native_request_sequence;
    bool native_irq, native_msi;
    atomic64_t native_direct_pages, native_demand_requests, native_waits, native_wait_ns;
    atomic64_t native_merged, native_inflight, native_peak;
    atomic64_t native_batches, native_prepared, native_prefetch_hits, native_prefetch_bytes;
    atomic64_t mapped_pages, page_map_ns, page_map_misses;
    bool lazy_memmap;
    struct mutex lock; /* control transactions and view lifetime */
    struct idax_view *views[IDAX_MAX_VIEWS];
    struct miscdevice misc;
    atomic64_t pool_acquired, pool_scanned, pool_released, pool_pending, pool_holds;
    int major;
};


u64 idax_binding_read(struct idax_device *, u64, unsigned int);
int idax_binding_ref(struct idax_device *, const struct idax_extent *, bool);
int idax_map_pages(struct idax_device *, u64 offset, u64 length);
int idax_view_get(struct idax_view *, const struct idax_extent *, u64 pages);
void idax_view_put(struct idax_view *, const struct idax_extent *, u64 pages);
void idax_view_release(struct idax_view *);
const struct idax_extent *idax_base_lookup(struct idax_view *, u64);
const struct idax_extent *idax_lookup(struct idax_view *, u64);
void idax_release_chunks(struct idax_view *);
void idax_release_ready(struct idax_view *);
long idax_ready_ioctl(struct idax_device *, void __user *);
long idax_native_catalog_ioctl(struct idax_device *, unsigned int, void __user *);
long idax_native_block_ioctl(struct idax_device *, void __user *);
long idax_native_ioctl(struct idax_device *, void __user *);
long idax_native_profile_ioctl(void __user *);
long idax_native_handoff_profile_ioctl(void __user *);
long idax_native_ranges_ioctl(void __user *);
long idax_native_dump_ioctl(struct idax_device *, void __user *);
long idax_native_catalog_ranges_ioctl(struct idax_device *, void __user *);
long idax_native_catalog_handoff_ioctl(struct idax_device *, void __user *);
void idax_native_requests_init(struct idax_device *);
int idax_native_windows_init(struct idax_device *);
long idax_lightweight_stats_ioctl(struct idax_device *, void __user *);
long idax_tail_stats_ioctl(void __user *);
long idax_native_read_stats_ioctl(struct idax_device *, void __user *);
long idax_native_mapping_stats_ioctl(struct idax_device *, void __user *);
int idax_stage(struct idax_view *, struct idax_checkpoint *);
int idax_activate(struct idax_view *, struct idax_checkpoint *);
void idax_cancel_stage(struct idax_view *);
void idax_retire_work(struct work_struct *);
long idax_checkpoint_ioctl(struct idax_device *, unsigned int, void __user *);
int idax_pool_attach(struct idax_device *, const struct idax_pool_attach *);
int idax_pool_prepare(struct idax_device *, struct idax_pool_prepare *, bool);
void idax_mmap_destroy(struct idax_view *);
int idax_mmap_ioctl(struct idax_device *, unsigned int, void __user *);
bool idax_mmap_profiling(struct dax_device *);
int idax_mmap_update_dax(struct dax_device *, struct address_space *, pgoff_t,
                         unsigned int, struct page **);
void idax_mmap_event(struct dax_device *, const struct dax_mmap_event *);
#endif
