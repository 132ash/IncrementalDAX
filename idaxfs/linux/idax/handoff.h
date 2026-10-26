/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_HANDOFF_H
#define IDAX_HANDOFF_H
#include <linux/fs.h>
struct idax_upper;
int idax_track(struct idax_upper *, struct address_space *, pgoff_t, struct page *);
int idax_capture(struct idax_upper *, u64 *);
int idax_restore(struct idax_upper *);
void idax_forget(struct idax_upper *);
void idax_wrprotect(struct idax_upper *, struct page *);
#endif
