/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef _LINUX_IDAX_NATIVE_CACHE_H
#define _LINUX_IDAX_NATIVE_CACHE_H
#include <linux/pagemap.h>
#include <linux/mm.h>

#ifdef CONFIG_IDAX
static inline void idax_catalog_invalidate(struct address_space *m)
{
    if (mapping_idax_native(m)) {
        WRITE_ONCE(m->idax_catalog_epoch, 0);
        m->idax_catalog_seq++; /* i_pages lock serializes removals. */
    }
}
int idax_catalog_activate(struct address_space *, pgoff_t, pgoff_t);
ssize_t idax_catalog_read(struct kiocb *, struct iov_iter *);
int idax_catalog_fault(struct address_space *, pgoff_t, pgoff_t);
int idax_catalog_dirty(struct inode *, loff_t, loff_t);
void idax_handoff_register(void);
int idax_handoff_layout(struct inode *);
void idax_handoff_presync(struct super_block *);
void idax_handoff_submit(struct folio *, u64);
void idax_handoff_complete(struct folio *, bool);
void idax_handoff_thaw(struct super_block *);
void idax_handoff_mkwrite(struct inode *, pgoff_t);
void idax_handoff_removed(struct address_space *, pgoff_t, unsigned int);
void idax_handoff_old_read(struct folio *, unsigned int);
void idax_catalog_residency(struct address_space *);
void idax_catalog_destroy(struct super_block *);
void idax_catalog_forget(struct inode *);
long idax_native_ranges_ioctl(void __user *);
void mapping_native_vmas(struct address_space *);
int mapping_native_writeprotect(struct address_space *, pgoff_t, unsigned int);
int mapping_native_insert(struct vm_area_struct *, unsigned long, struct page **, unsigned long *);
int idax_cache_write_begin(const struct kiocb *, struct address_space *, loff_t,
    unsigned, struct folio **, void **,
    int (*)(const struct kiocb *, struct address_space *, loff_t, unsigned, struct folio **, void **));
int idax_cache_write_end(const struct kiocb *, struct address_space *, loff_t,
    unsigned, unsigned, struct folio *, void *,
    int (*)(const struct kiocb *, struct address_space *, loff_t, unsigned, unsigned, struct folio *, void *));
int idax_cache_cow(struct address_space *, pgoff_t, gfp_t);
ssize_t idax_cache_read(struct kiocb *, struct iov_iter *);
vm_fault_t idax_cache_fault(struct vm_fault *);
vm_fault_t idax_cache_mkwrite(struct vm_fault *);
void idax_cache_erase(struct address_space *, void *);
void idax_cache_invalidate(struct address_space *, pgoff_t, pgoff_t);
int idax_cache_materialize(struct address_space *, pgoff_t, pgoff_t);
#else
static inline void idax_catalog_invalidate(struct address_space *m) {}
static inline int idax_catalog_activate(struct address_space *m, pgoff_t first, pgoff_t last) { return 0; }
static inline ssize_t idax_catalog_read(struct kiocb *iocb, struct iov_iter *to) { return -EOPNOTSUPP; }
static inline int idax_catalog_fault(struct address_space *m, pgoff_t first, pgoff_t last) { return 0; }
static inline int idax_catalog_dirty(struct inode *i, loff_t s, loff_t e) { return 0; }
static inline void idax_handoff_register(void) {}
static inline int idax_handoff_layout(struct inode *i) { return 0; }
static inline void idax_handoff_presync(struct super_block *sb) {}
static inline void idax_handoff_submit(struct folio *f, u64 b) {}
static inline void idax_handoff_complete(struct folio *f, bool ok) {}
static inline void idax_handoff_thaw(struct super_block *sb) {}
static inline void idax_handoff_mkwrite(struct inode *i, pgoff_t p) {}
static inline void idax_handoff_removed(struct address_space *m, pgoff_t i, unsigned int n) {}
static inline void idax_handoff_old_read(struct folio *f, unsigned int size) {}
static inline void idax_catalog_residency(struct address_space *m) {}
static inline void idax_catalog_destroy(struct super_block *s) {}
static inline void idax_catalog_forget(struct inode *i) {}
static inline int idax_cache_cow(struct address_space *m, pgoff_t i, gfp_t g) { return 0; }
static inline ssize_t idax_cache_read(struct kiocb *i, struct iov_iter *v) { return 0; }
static inline vm_fault_t idax_cache_fault(struct vm_fault *v) { return 0; }
static inline vm_fault_t idax_cache_mkwrite(struct vm_fault *v) { return VM_FAULT_SIGBUS; }
static inline void idax_cache_erase(struct address_space *m, void *e) { }
static inline void idax_cache_invalidate(struct address_space *m, pgoff_t s, pgoff_t e) { }
static inline int idax_cache_materialize(struct address_space *m, pgoff_t s, pgoff_t e) { return 0; }
#endif
#endif
