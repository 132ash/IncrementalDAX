/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef _LINUX_IDAX_LATE_H
#define _LINUX_IDAX_LATE_H

#include <linux/types.h>
struct bio;
struct buffer_head;
struct folio;
struct ext4_io_submit;
struct ext4_io_end;
struct ext4_map_blocks;
struct inode;
struct kernel_param;
struct super_block;

extern unsigned int idax_late_mode;
void idax_late_reserve(void);
int idax_late_set(const char *, const struct kernel_param *);
int idax_late_stats(char *, const struct kernel_param *);
u64 idax_late_mmio(struct super_block *, u64);
void idax_late_allocated(struct inode *, const struct ext4_map_blocks *, int);
bool idax_late_held(struct folio *);
int idax_late_submit(struct ext4_io_submit *, struct folio *, struct buffer_head *);
void idax_late_completed(struct bio *);
void idax_late_converted(struct ext4_io_end *, int);
int idax_late_freeze(struct super_block *);

#endif
