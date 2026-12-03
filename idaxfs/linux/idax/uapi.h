/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_UAPI_H
#define IDAX_UAPI_H
#include <linux/types.h>
#include <linux/ioctl.h>

/* Byte units throughout; every range is a nonempty multiple of 4096. */
struct idax_extent {
    __u64 logical, offset, length, binding, generation;
};
struct idax_create {
    __u64 length, generation, extents;
    __u32 count, id;
};
/* Diagnostic snapshot; fd identifies a file on the selected view. */
struct idax_inspect {
    __u32 id;
    __s32 fd;
    __u64 logical, pfn, shares, dax_entries, data_folios;
    __u64 dax_calls, bio_bytes, capacity;
    __u64 page_metadata_bytes;
};
#define IDAX_CREATE _IOWR('I', 1, struct idax_create)
/* Versioned range installation; the record size stays 40 bytes. Bit 63 of
 * offset means repeat this one source page across the logical range. All
 * other offset bits name its aperture address. CREATE v1 rejects this bit;
 * it is never legal in pending pages, READY or checkpoint delta records. */
#define IDAX_OFFSET_REPEAT (1ULL << 63)
#define IDAX_CREATE_RANGES _IOWR('I', 39, struct idax_create)
#define IDAX_DESTROY _IOW('I', 2, __u32)
#define IDAX_INSPECT _IOWR('I', 3, struct idax_inspect)
/* Attach a fresh, exclusive block file before any view opens. No reattach. */
struct idax_attach_upper {
    __u32 id;
    __s32 fd;
};
struct idax_page_status {
    __u32 id, state; /* 0: shared, 1: private */
    __u64 logical, upper_offset, private_pages, capacity_pages;
    __u64 cow_bytes, write_bytes, read_bytes, flushes;
    __s32 error;
    __u32 reserved;
};
#define IDAX_ATTACH_UPPER _IOW('I', 4, struct idax_attach_upper)
#define IDAX_PAGE_STATUS _IOWR('I', 5, struct idax_page_status)
struct idax_change { __u64 logical, offset; };
/* count is caller capacity on DUMP/INSTALL, actual private count on PREPARE.
 * fd is a file on the mounted filesystem for PREPARE, fresh upper for INSTALL.
 * states: 0 running, 1 prepared (abortable), 2 detached, 3 installed,
 * 4 installing aliases (paused, retry INSTALL; ABORT forbidden). */
struct idax_checkpoint {
    __u32 id;
    __s32 fd;
    __u64 generation, entries;
    __u32 count, state;
    __u64 scanned_inodes, sealed_layer;
};
#define IDAX_PREPARE _IOWR('I', 6, struct idax_checkpoint)
#define IDAX_DETACH _IOWR('I', 7, struct idax_checkpoint)
#define IDAX_DUMP _IOWR('I', 8, struct idax_checkpoint)
#define IDAX_INSTALL _IOWR('I', 9, struct idax_checkpoint)
#define IDAX_FINISH _IOWR('I', 10, struct idax_checkpoint)
#define IDAX_ABORT _IOWR('I', 11, struct idax_checkpoint)
#define IDAX_CHECKPOINT_STATUS _IOWR('I', 12, struct idax_checkpoint)
/* Pending extents are exactly one page: offset=0, binding=U64_MAX,
 * generation=request token. They never expose the aperture placeholder. */
struct idax_ready {
    __u32 id, reserved;
    __u64 view_generation, token;
    struct idax_extent extent;
};
#define IDAX_READY_PAGE _IOW('I', 13, struct idax_ready)
struct idax_resident { __u32 id, reserved; __u64 capacity; };
#define IDAX_RESIDENT _IOW('I', 14, struct idax_resident)
#define IDAX_RECEIPTS _IOWR('I', 15, struct idax_checkpoint)
/* Per-upper allocation counters. Metadata bytes exclude xarray/slab overhead. */
struct idax_cache_stats {
    __u32 id, reserved;
    __u64 resident_pages, resident_limit, peak_resident_pages, changed_pages;
    __u64 dirty_pages, mmap_retained_pages, evictions, reloads, pressure_write_pages;
    __u64 file_entries, file_chunks, state_chunks;
    __u64 cache_metadata_bytes, private_metadata_bytes;
};
#define IDAX_CACHE_STATS _IOWR('I', 16, struct idax_cache_stats)
/* CPU-local hot-path counters, summed on request. */
struct idax_access_stats {
    __u32 id, reserved;
    __u64 read_bytes, cached_calls, upper_read_locks, range_read_locks;
    __u64 page_locks, private_pages, shared_bytes, copy_calls;
    __u64 snapshot_bytes, nofault_short;
};
#define IDAX_ACCESS_STATS _IOWR('I', 17, struct idax_access_stats)
struct idax_reclaim_stats {
    __u32 id, reserved;
    __u64 lazy_candidates, lazy_candidate_pages, lazy_scanned, lazy_released;
    __u64 lazy_batches, lazy_overflows, lazy_oldest_ms;
};
#define IDAX_RECLAIM_STATS _IOWR('I', 18, struct idax_reclaim_stats)
/* Cumulative per-epoch counters. Sequence units are completed page writes,
 * not application writes; durable_sequence advances only after device FLUSH. */
#define IDAX_WB_BACKGROUND 0
#define IDAX_WB_FSYNC 1
#define IDAX_WB_PRESSURE 2
#define IDAX_WB_CHECKPOINT 3
#define IDAX_WB_SOURCES 4
struct idax_writeback_source {
    __u64 rounds, submitted_pages, completed_pages, redirtied_pages, errors;
    __u64 wait_ns, work_ns, last_start_ns, last_end_ns;
    __u64 snapshot_ns, submit_ns, bio_wait_ns;
};
struct idax_writeback_stats {
    __u32 id, reserved;
    __u64 dirty_pages, oldest_dirty_ms, queued_pages;
    __u64 completed_sequence, durable_sequence, flushes, flush_ns;
    __u64 wrprotect_pages, wrprotect_ns;
    struct idax_writeback_source source[IDAX_WB_SOURCES];
};
#define IDAX_WRITEBACK_STATS _IOWR('I', 19, struct idax_writeback_stats)
/* Incremental, stable range registration. scanned_inodes carries the layout
 * revision for STAGE/ACTIVATE. A stage acknowledges only exact upper members. */
struct idax_stage_range { struct idax_extent extent; __u64 physical; };
#define IDAX_STAGE _IOWR('I', 20, struct idax_checkpoint)
#define IDAX_ACTIVATE _IOWR('I', 21, struct idax_checkpoint)
#define IDAX_CANCEL_STAGE _IOWR('I', 22, struct idax_checkpoint)
struct idax_checkpoint_stats {
    __u32 id, reserved;
    __u64 retired_bytes, retire_ns, retired_epochs, tail_pages, tail_chunks;
};
#define IDAX_CHECKPOINT_STATS _IOWR('I', 23, struct idax_checkpoint_stats)
#define IDAX_PREPARE_RANGES _IOWR('I', 24, struct idax_checkpoint)
#define IDAX_PREPARE_MEMORY _IOWR('I', 26, struct idax_checkpoint)
#define IDAX_DURABLE_ACK _IOWR('I', 27, struct idax_checkpoint)
/* DUMP_MEMORY returns logical members; offset is one when copying is needed. */
#define IDAX_DUMP_MEMORY _IOWR('I', 28, struct idax_checkpoint)
#define IDAX_MEMORY_MEMBERS _IOWR('I', 29, struct idax_checkpoint)
/* Compact membership: one block covers 64 logical pages. scanned_inodes
 * returns the membership revision (monotonic page count within this upper).
 * count is block capacity on input and emitted blocks on output. */
struct idax_memory_block { __u64 logical, members, dirty; };
#define IDAX_MEMORY_BLOCKS _IOWR('I', 30, struct idax_checkpoint)
#define IDAX_FROZEN_BLOCKS _IOWR('I', 31, struct idax_checkpoint)
struct idax_pool_attach { __u32 id, reserved; __u64 binding, generation; };
#define IDAX_ATTACH_POOL _IOW('I', 25, struct idax_pool_attach)
struct idax_pool_prepare {
    __u32 id, reserved;
    __u64 binding, generation, offset, length, prepared_pages, elapsed_ns;
};
#define IDAX_PREPARE_POOL _IOWR('I', 32, struct idax_pool_prepare)
#define IDAX_CANCEL_POOL _IOWR('I', 33, struct idax_pool_prepare)
struct idax_transition_stats {
    __u32 id, reserved;
    __u64 pending, consumed, cancelled, prepare_failures, fill_retries;
    __u64 unprepared, old_bytes, index_converted, index_fallback;
    __u64 registry_ready, registry_fallback, commit_calls;
};
#define IDAX_TRANSITION_STATS _IOWR('I', 34, struct idax_transition_stats)
/* View-lifetime diagnostic totals; flags: bit 0 reserved, bit 1 profiling.
 * Sample differences around a workload. Times are nanoseconds. */
struct idax_mmap_stats {
    __u32 id, flags;
    __u64 source_switch_pages, switch_pages_with_ptes;
    __u64 pte_revoked, pte_installed_write, vma_visits, vma_scan_pages;
    __u64 unmap_ns, tlb_ns, faults, reserved_lazy_faults;
    __u64 source_lookup_ns, pte_install_ns, pte_installed_fault;
    __u64 reserved_first_revisits, reserved_first_revisit_ns, reserved_first_revisit_max_ns;
    __u64 profile_dropped, input_copy_ns, state_update_ns;
};
#define IDAX_MMAP_STATS _IOWR('I', 35, struct idax_mmap_stats)
/* Query a switched file page by st_ino and page offset, without touching it.
 * source_generation is the checkpoint generation owning the selected page;
 * current private pages belong to the next checkpoint generation. */
struct idax_mmap_page {
    __u32 id, flags;
    __u64 inode, file_page, logical;
    __u64 switch_generation, reserved_first_switch_generation;
    __u64 source_generation, source_layer, source_private;
    __u64 faults, installs, reserved_pending_ptes, reserved_first_revisit_ns;
};
#define IDAX_MMAP_PAGE _IOWR('I', 36, struct idax_mmap_page)
/* File writes and stale mapping cleanup, cumulative within an upper. */
struct idax_file_stats {
    __u32 id, reserved;
    __u64 unmapped_pages, mapped_pages, stale_indexes, stale_registrations, mappings;
};
#define IDAX_FILE_STATS _IOWR('I', 37, struct idax_file_stats)
/* Device lifetime pool-slot totals; pending and holds are current counts. */
struct idax_pool_stats {
    __u64 acquired, scanned, released, pending, holds;
};
#define IDAX_POOL_STATS _IOR('I', 38, struct idax_pool_stats)
struct idax_memmap_stats {
    __u64 capacity, registered_pages, page_sizeof, metadata_bytes, regions, registration_ns;
};
#define IDAX_MEMMAP_STATS _IOR('I', 40, struct idax_memmap_stats)
/* File-coordinate immutable runs, resolved from the frozen native index. */
struct idax_native_install {
    __s32 fd;
    __u32 count;
    __u64 extents, installed, reserved;
};
#define IDAX_NATIVE_HANDOFF 1ULL /* reserved: preserve shared and absent entries */
#define IDAX_NATIVE_INSTALL _IOWR('I', 41, struct idax_native_install)
struct idax_native_status {
    __s32 fd;
    __u32 reserved;
    __u64 shared_pages, private_pages;
};
#define IDAX_NATIVE_STATUS _IOWR('I', 42, struct idax_native_status)
struct idax_native_profile { __u64 values[10]; };
#define IDAX_NATIVE_PROFILE _IOR('I', 43, struct idax_native_profile)
struct idax_native_handoff_profile { __u64 values[8]; };
#define IDAX_NATIVE_HANDOFF_PROFILE _IOR('I', 44, struct idax_native_handoff_profile)
struct idax_native_ranges {
    __s32 fd;
    __u32 reserved;
    __u64 shared_pages, private_pages, ranges, singleton_ranges, range_bytes, xarray_bytes;
};
#define IDAX_NATIVE_RANGES _IOWR('I', 45, struct idax_native_ranges)
/* flags: 1 ordinary resident folios, 2 prepared/accessed immutable ranges,
 * 4 mmap demand faults, 8 copied read pages, 16 successful PTE publication. cursor and
 * extents use file page/byte coordinates respectively. count is capacity/out. */
struct idax_native_dump {
    __s32 fd;
    __u32 count;
    __u64 extents, cursor, flags;
};
#define IDAX_NATIVE_DUMP _IOWR('I', 46, struct idax_native_dump)
struct idax_native_mapping_stats { __u64 values[8]; };
#define IDAX_NATIVE_MAPPING_STATS _IOR('I', 47, struct idax_native_mapping_stats)
struct idax_native_read_stats { __u64 values[8]; };
#define IDAX_NATIVE_READ_STATS _IOR('I', 48, struct idax_native_read_stats)
#define IDAX_MAX_VIEWS 16
#define IDAX_MAX_EXTENTS (1U << 20)
/* Mount catalog records use inode identity and source coordinates, no paths. */
struct idax_catalog_record { __u64 ino, generation, size, extents, count; };
struct idax_catalog_change { __u64 ino, generation, first, last; };
struct idax_catalog_request { __s32 fd; __u32 count; __u64 rows, cursor, flags; };
#define IDAX_NATIVE_CATALOG _IOWR('I', 49, struct idax_catalog_request)
#define IDAX_NATIVE_CHANGES _IOWR('I', 50, struct idax_catalog_request)
#define IDAX_NATIVE_CATALOG_STATE _IOWR('I', 51, struct idax_catalog_request)
#define IDAX_NATIVE_DEVICE_RANGES _IOWR('I', 52, struct idax_native_dump)
/* Frozen mount enumeration. (ino, page) is the next unprocessed coordinate;
 * epoch binds all batches to one publication. mode 1: resident, 2: hot. */
struct idax_catalog_ranges {
    __s32 fd;
    __u32 count;
    __u64 rows, ino, page, mode, epoch, visited;
};
struct idax_catalog_range {
    __u64 ino, generation, size;
    struct idax_extent extent;
};
#define IDAX_NATIVE_CATALOG_RANGES _IOWR('I', 53, struct idax_catalog_ranges)
#define IDAX_NATIVE_CATALOG_HANDOFF _IOWR('I', 54, struct idax_catalog_request)
struct idax_lightweight_stats { __u64 values[16]; };
#define IDAX_LIGHTWEIGHT_STATS _IOR('I', 55, struct idax_lightweight_stats)
struct idax_tail_stats { __u64 values[8]; };
#define IDAX_TAIL_STATS _IOR('I', 56, struct idax_tail_stats)
/* Frozen root transaction: begin, resources, mutable coverage, commit, stats,
 * abort. Only commit changes the visible root. All transfers are bounded. */
struct idax_block_request {
    __s32 fd; __u32 operation;
    __u64 generation, image_bytes, entry, level, minimum;
    __u64 rows, count, mutable_count, flags;
};
struct idax_block_resource {
    __u64 kind, slot, offset, length, binding, generation;
};
struct idax_block_mutable { __u64 logical, length; };
#define IDAX_NATIVE_BLOCK_ROOT _IOWR('I', 57, struct idax_block_request)
#endif
