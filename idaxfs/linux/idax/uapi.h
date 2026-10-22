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
#define IDAX_MAX_VIEWS 16
#define IDAX_MAX_EXTENTS 65536
#endif
