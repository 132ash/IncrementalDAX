/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_PAGE_MAP_H
#define IDAX_PAGE_MAP_H

#include <linux/types.h>

struct idax_device;
long idax_device_ranges_ioctl(struct idax_device *d, void __user *arg);

/* Control-path registration, outside inode/mapping/upper locks. A successful
 * get owns one reference in each intersecting 2 MiB subsection. Contiguous
 * missing subsections register once and retire as one group when all their
 * references leave. Its matching put must use the same range after removing
 * all entries/PTEs that could acquire new page references. The caller retains
 * its backing binding until existing GUP/pipe references leave. A failed get
 * owns no references. Native registration requires lazy_memmap and rejects
 * any subsection already registered for a legacy view or writable pool. */
int idax_get_pages(struct idax_device *d, u64 offset, u64 length);
void idax_put_pages(struct idax_device *d, u64 offset, u64 length);

/* Call with an acquired source range after blocking new references through
 * that source. True means some page has references beyond the pgmap owner's
 * baseline. A false result allows releasing this source's backing binding;
 * overlapping live sources still own their own binding references. */
bool idax_pages_busy(struct idax_device *d, u64 offset, u64 length);

#endif
