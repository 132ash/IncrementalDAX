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
#define IDAX_MAX_VIEWS 16
#define IDAX_MAX_EXTENTS 65536
#endif
