/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef IDAX_HANDOFF_H
#define IDAX_HANDOFF_H
#include <linux/fs.h>
struct idax_upper;
struct idax_mapping;
int idax_prepare_mapping(struct idax_upper *, struct address_space *, pgoff_t,
                         u64, u64, struct idax_mapping **);
int idax_track_prepared(struct idax_upper *, struct address_space *, pgoff_t,
                        struct page *, u64, u64, struct idax_mapping **);
void idax_unprepare_mapping(struct idax_mapping **);
int idax_track(struct idax_upper *, struct address_space *, pgoff_t, struct page *, u64);
int idax_track_locked(struct idax_upper *, struct address_space *, pgoff_t, struct page *, u64);
u64 idax_mapping_metadata_bytes(struct idax_upper *);
void idax_cancel_prepared_mappings(struct idax_upper *, u64, u64);
void idax_drop_indexes(struct idax_upper *);
void idax_unmapped(struct idax_upper *, struct address_space *, pgoff_t, pgoff_t);
unsigned int idax_reclaim_mappings(struct idax_upper *, bool);
void idax_forget_candidates(struct idax_upper *);
int idax_capture(struct idax_upper *, u64 *);
int idax_restore(struct idax_upper *);
void idax_forget(struct idax_upper *);
void idax_prune(struct idax_upper *);
void idax_untrack_range(struct idax_upper *, struct address_space *, pgoff_t, pgoff_t);
void idax_wrprotect(struct idax_upper *, struct page *);
#endif
