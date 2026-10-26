// SPDX-License-Identifier: GPL-2.0-only
/* Track only private file offsets. The mapping interval tree includes forked
 * aliases; anonymous MAP_PRIVATE PTEs are excluded by their physical identity.
 * Native unmap/fault helpers own rmap, notifier, PTE locking and TLB handling. */
#include <linux/mm.h>
#include <linux/pagewalk.h>
#include <linux/pagemap.h>
#include <linux/sched/mm.h>
#include <linux/rmap.h>
#include <linux/moduleparam.h>
#include "upper.h"
#include "handoff.h"

/* Opt-in deterministic fault injection, disabled in normal operation. */
#ifdef CONFIG_FAULT_INJECTION
static int restore_fail_after = -1;
module_param(restore_fail_after, int, 0600);
MODULE_PARM_DESC(restore_fail_after, "Fail alias restoration once after N aliases (-1 disables)");
#endif

struct idax_alias {
    struct list_head node;
    struct mm_struct *mm;
    unsigned long address;
};
struct idax_mapping {
    struct list_head node, aliases;
    struct inode *inode;
    pgoff_t index;
    struct page *page; /* upper owns the reference */
};

static void forget_aliases(struct idax_mapping *m)
{
    struct idax_alias *a, *next;
    list_for_each_entry_safe(a, next, &m->aliases, node) {
        list_del(&a->node);
        mmdrop(a->mm);
        kfree(a);
    }
}

int idax_track(struct idax_upper *u, struct address_space *mapping,
               pgoff_t index, struct page *page)
{
    struct idax_mapping *m;
    int ret = 0;
    if (!u->resident)
        return 0;
    mutex_lock(&u->mapping_lock);
    list_for_each_entry(m, &u->mappings, node) {
        if (m->inode == mapping->host && m->index == index) {
            if (u->mapping_frozen && m->page != page)
                ret = -EBUSY;
            else if (!u->mapping_frozen)
                m->page = page;
            goto out;
        }
    }
    if (u->mapping_frozen) { ret = -EBUSY; goto out; }
    m = kzalloc(sizeof(*m), GFP_NOIO);
    if (!m) { ret = -ENOMEM; goto out; }
    m->inode = igrab(mapping->host);
    if (!m->inode) { kfree(m); ret = -ESTALE; goto out; }
    m->index = index;
    m->page = page;
    INIT_LIST_HEAD(&m->aliases);
    list_add_tail(&m->node, &u->mappings);
out:
    mutex_unlock(&u->mapping_lock);
    return ret;
}

static int capture_pte(pte_t *pte, unsigned long address,
                        unsigned long end, struct mm_walk *walk)
{
    struct idax_mapping *m = walk->private;
    struct idax_alias *a;
    pte_t entry = ptep_get(pte);
    if (!pte_present(entry) || pte_pfn(entry) != page_to_pfn(m->page))
        return 0;
    a = kzalloc(sizeof(*a), GFP_ATOMIC);
    if (!a)
        return -ENOMEM;
    a->mm = walk->mm;
    mmgrab(a->mm);
    a->address = address;
    list_add_tail(&a->node, &m->aliases);
    return 0;
}

static const struct mm_walk_ops capture_ops = { .pte_entry = capture_pte };

/* Caller excludes new private PTE insertion with the view's fault gate.
 * Native rmap handles forked shared aliases, PTE locks, notifiers and TLBs;
 * anonymous COW pages do not match this PFN. No invalidate_lock is acquired. */
void idax_wrprotect(struct idax_upper *u, struct page *page)
{
    struct idax_mapping *m;
    mutex_lock(&u->mapping_lock);
    list_for_each_entry(m, &u->mappings, node)
        if (m->page == page)
            mapping_wrprotect_range(m->inode->i_mapping, m->index,
                                    page_to_pfn(page), 1);
    mutex_unlock(&u->mapping_lock);
}

int idax_capture(struct idax_upper *u, u64 *scanned)
{
    struct idax_mapping *m;
    int ret = 0;
    *scanned = 0;
    mutex_lock(&u->mapping_lock);
    u->mapping_frozen = true;
    mutex_unlock(&u->mapping_lock);
    /* Never hold the registry lock while acquiring mapping locks: a fault
     * takes invalidate_lock before registering its private offset. The frozen
     * registry cannot grow/change until ABORT or the old upper is retired. */
    /* All fallible capture/pin checks precede revoking any PTE. */
    list_for_each_entry(m, &u->mappings, node) {
        struct address_space *mapping = m->inode->i_mapping;
        forget_aliases(m);
        if (folio_maybe_dma_pinned(page_folio(m->page))) { ret = -EBUSY; break; }
        i_mmap_lock_read(mapping);
        ret = walk_page_mapping(mapping, m->index, 1, &capture_ops, m);
        i_mmap_unlock_read(mapping);
        if (ret)
            break;
        (*scanned)++;
    }
    if (!ret) {
        list_for_each_entry(m, &u->mappings, node) {
            struct address_space *mapping = m->inode->i_mapping;
            filemap_invalidate_lock(mapping);
            unmap_mapping_range(mapping, (loff_t)m->index << PAGE_SHIFT, PAGE_SIZE, 0);
            filemap_invalidate_unlock(mapping);
        }
    }
    if (ret) {
        mutex_lock(&u->mapping_lock);
        u->mapping_frozen = false;
        mutex_unlock(&u->mapping_lock);
    }
    return ret;
}

int idax_restore(struct idax_upper *u)
{
    struct idax_mapping *m;
    int ret = 0;
    /* The controller holds the view in INSTALL; faults below operate on the
     * new immutable view. Only aliases present at PREPARE are refaulted. */
    list_for_each_entry(m, &u->mappings, node) {
        struct idax_alias *a;
        list_for_each_entry(a, &m->aliases, node) {
            struct vm_area_struct *vma;
            vm_fault_t result = 0;
            if (!mmget_not_zero(a->mm))
                continue;
            mmap_read_lock(a->mm);
            vma = find_vma(a->mm, a->address);
            if (vma && vma->vm_start <= a->address && vma->vm_file &&
                vma->vm_file->f_mapping == m->inode->i_mapping &&
                vma->vm_pgoff + ((a->address - vma->vm_start) >> PAGE_SHIFT) == m->index &&
                (vma->vm_flags & (VM_READ | VM_EXEC)))
                result = handle_mm_fault(vma, a->address, FAULT_FLAG_REMOTE, NULL);
            mmap_read_unlock(a->mm);
            mmput(a->mm);
            if (result & (VM_FAULT_ERROR | VM_FAULT_RETRY)) {
                ret = -EIO;
                goto out;
            }
#ifdef CONFIG_FAULT_INJECTION
            if (READ_ONCE(restore_fail_after) >= 0 &&
                --restore_fail_after <= 0) {
                WRITE_ONCE(restore_fail_after, -1);
                ret = -EINTR;
                goto out;
            }
#endif
        }
    }
out:
    return ret;
}

void idax_forget(struct idax_upper *u)
{
    struct idax_mapping *m, *next;
    LIST_HEAD(retired);
    if (!u)
        return;
    mutex_lock(&u->mapping_lock);
    list_splice_init(&u->mappings, &retired);
    mutex_unlock(&u->mapping_lock);
    list_for_each_entry_safe(m, next, &retired, node) {
        list_del(&m->node);
        forget_aliases(m);
        iput(m->inode);
        kfree(m);
    }
}
