// SPDX-License-Identifier: GPL-2.0-only
/* Track only private file offsets. The mapping interval tree includes forked
 * aliases; anonymous MAP_PRIVATE PTEs are excluded by their physical identity.
 * Native unmap/fault helpers own rmap, notifier, PTE locking and TLB handling. */
#include <linux/mm.h>
#include <linux/dax.h>
#include <linux/pagewalk.h>
#include <linux/pagemap.h>
#include <linux/sched/mm.h>
#include <linux/rmap.h>
#include <linux/moduleparam.h>
#include <linux/list_sort.h>
#include "upper.h"
#include "handoff.h"

/* Opt-in deterministic fault injection, disabled in normal operation. */
#ifdef CONFIG_FAULT_INJECTION
static int restore_fail_after = -1;
module_param(restore_fail_after, int, 0600);
MODULE_PARM_DESC(restore_fail_after, "Fail alias restoration once after N aliases (-1 disables)");
static int track_fail_after = -1;
module_param(track_fail_after, int, 0600);
MODULE_PARM_DESC(track_fail_after, "Fail one new mapping allocation after N registrations (-1 disables)");
#endif

struct idax_alias {
    struct list_head node;
    struct mm_struct *mm;
    unsigned long address;
};
struct idax_mapping {
    struct list_head node, aliases;
    struct hlist_node by_offset, by_page;
    struct rb_node order;
    struct inode *inode;
    pgoff_t index;
    u64 logical;
    struct page *page; /* NULL reserves metadata; otherwise upper owns the reference */
    struct idax_mapping **prepared_slot; /* descriptor backlink, mapping_lock */
    u64 cookie;
};

u64 idax_mapping_metadata_bytes(struct idax_upper *u)
{
    lockdep_assert_held(&u->mapping_lock);
    return u->mapping_count * sizeof(struct idax_mapping);
}

struct idax_candidate {
    struct list_head node;
    struct inode *inode;
    pgoff_t first, next, last;
    unsigned long queued, ready;
    bool retry;
};

static bool lazy_reclaim = true;
static unsigned int reclaim_delay_ms = 1000;
static unsigned int reclaim_min_pages = 16384;
static unsigned int reclaim_batch_pages = 8192;
module_param(lazy_reclaim, bool, 0444);
module_param(reclaim_delay_ms, uint, 0444);
module_param(reclaim_min_pages, uint, 0444);
module_param(reclaim_batch_pages, uint, 0444);
MODULE_PARM_DESC(lazy_reclaim, "Reclaim unmapped private folios in delayed batches");
MODULE_PARM_DESC(reclaim_delay_ms, "Unmapped range retention in milliseconds");
MODULE_PARM_DESC(reclaim_min_pages, "Minimum candidate pages before delayed reclaim");
MODULE_PARM_DESC(reclaim_batch_pages, "Maximum candidate pages scanned per pass");

/* vm_ops.close owns mmap_lock. Only queue work here; the worker acquires the
 * fault gate after leaving MM teardown and checks native PTE/GUP references. */
void idax_unmapped(struct idax_upper *u, struct address_space *mapping,
                   pgoff_t first, pgoff_t count)
{
    struct idax_candidate *c, *fresh;
    unsigned long flags;
    pgoff_t last;

    if (!u || !u->resident || !lazy_reclaim || !count || READ_ONCE(u->quiesced))
        return;
    last = first + count - 1;
    if (last < first)
        last = ULONG_MAX;
    fresh = kzalloc(sizeof(*fresh), GFP_ATOMIC);
    if (fresh)
        fresh->inode = igrab(mapping->host);
    spin_lock_irqsave(&u->candidate_lock, flags);
    if (READ_ONCE(u->quiesced))
        goto queued;
    u->lazy_candidates++;
    list_for_each_entry(c, &u->reclaim_candidates, node) {
        if (c->inode != mapping->host ||
            (first > c->last && first - c->last > 1) ||
            (c->first > last && c->first - last > 1))
            continue;
        u->lazy_candidate_pages -= c->last - c->first + 1;
        c->first = min(c->first, first);
        c->next = min(c->next, first);
        c->last = max(c->last, last);
        c->ready = jiffies + msecs_to_jiffies(reclaim_delay_ms);
        u->lazy_candidate_pages += c->last - c->first + 1;
        goto queued;
    }
    if (fresh && fresh->inode && u->candidate_count < 64) {
        fresh->first = fresh->next = first;
        fresh->last = last;
        fresh->queued = jiffies;
        fresh->ready = jiffies + msecs_to_jiffies(reclaim_delay_ms);
        list_add_tail(&fresh->node, &u->reclaim_candidates);
        u->candidate_count++;
        u->lazy_candidate_pages += last - first + 1;
        fresh = NULL;
    } else {
        u->reclaim_overflow = true;
        u->lazy_overflows++;
    }
queued:
    spin_unlock_irqrestore(&u->candidate_lock, flags);
    if (fresh) {
        if (fresh->inode)
            iput(fresh->inode);
        kfree(fresh);
    }
    /* The existing 100 ms upper worker owns writeback and epoch cancellation. */
}

static unsigned long offset_key(struct address_space *mapping, pgoff_t index)
{
    return (unsigned long)mapping ^ hash_long(index, BITS_PER_LONG);
}

static void forget_aliases(struct idax_mapping *m)
{
    struct idax_alias *a, *next;
    list_for_each_entry_safe(a, next, &m->aliases, node) {
        list_del(&a->node);
        mmdrop(a->mm);
        kfree(a);
    }
}

static void request_mapping_scan(struct idax_upper *u)
{
    unsigned long flags;

    spin_lock_irqsave(&u->candidate_lock, flags);
    u->reclaim_overflow = true;
    spin_unlock_irqrestore(&u->candidate_lock, flags);
}

static bool mapping_before(const struct idax_mapping *a, const struct idax_mapping *b)
{
    if (a->inode != b->inode)
        return (unsigned long)a->inode < (unsigned long)b->inode;
    if (a->index != b->index)
        return a->index < b->index;
    return (unsigned long)a < (unsigned long)b;
}

static void order_insert(struct idax_upper *u, struct idax_mapping *m)
{
    struct rb_node **link = &u->mapping_order.rb_node, *parent = NULL;
    bool rightmost = true;

    /* Sequential file offsets append after the current maximum. */
    if (u->mapping_rightmost &&
        mapping_before(rb_entry(u->mapping_rightmost, struct idax_mapping, order), m)) {
        parent = u->mapping_rightmost;
        link = &parent->rb_right;
    } else {
        while (*link) {
            struct idax_mapping *old = rb_entry(*link, struct idax_mapping, order);
            bool left = mapping_before(m, old);
            parent = *link;
            if (left)
                rightmost = false;
            link = left ? &parent->rb_left : &parent->rb_right;
        }
    }
    rb_link_node(&m->order, parent, link);
    rb_insert_color(&m->order, &u->mapping_order);
    if (rightmost)
        u->mapping_rightmost = &m->order;
}

void idax_unprepare_mapping(struct idax_mapping **slot)
{
    if (*slot) {
        (*slot)->prepared_slot = NULL;
        *slot = NULL;
    }
}

static void clear_prepared(struct idax_mapping *m)
{
    if (m->prepared_slot)
        idax_unprepare_mapping(m->prepared_slot);
}

int idax_track_locked(struct idax_upper *u, struct address_space *mapping,
               pgoff_t index, struct page *page, u64 logical)
{
    struct idax_mapping *m, *previous = NULL, *prepared = NULL;
    int ret = 0;
    if (!u->resident)
        return 0;
    /* The fault gate excludes registry reclamation. A temporary reference
     * protects the folio until successful registration commits its retention. */
    lockdep_assert_held(&u->mapping_lock);
    lockdep_assert_held_write(&u->lock);
    hash_for_each_possible(u->mapping_offsets, m, by_offset, offset_key(mapping, index)) {
        if (m->inode == mapping->host && m->index == index) {
            if (!page || m->page == page)
                goto out;
            if (!m->page)
                prepared = m;
            else
                previous = m;
            break;
        }
    }
    if (u->mapping_frozen) { ret = -EBUSY; goto out; }
#ifdef CONFIG_FAULT_INJECTION
    if (page && READ_ONCE(track_fail_after) >= 0) {
        if (!track_fail_after--) {
            ret = -ENOMEM;
            goto out;
        }
    }
#endif
    if (prepared) {
        clear_prepared(prepared);
        prepared->page = page;
        prepared->logical = logical;
        hash_add(u->mapping_pages, &prepared->by_page, (unsigned long)page);
        goto out;
    }
    m = kzalloc(sizeof(*m), GFP_NOIO);
    if (!m) { ret = -ENOMEM; goto out; }
    m->inode = igrab(mapping->host);
    if (!m->inode) { kfree(m); ret = -ESTALE; goto out; }
    m->index = index;
    m->logical = logical;
    m->page = page;
    INIT_LIST_HEAD(&m->aliases);
    if (previous) {
        /* Truncate or hole punch can reallocate this file offset. Keep the
         * old PFN and its inode reference until native users drain; only the
         * new registration answers offset lookups. The worker owns release. */
        hash_del(&previous->by_offset);
        request_mapping_scan(u);
    }
    list_add_tail(&m->node, &u->mappings);
    order_insert(u, m);
    hash_add(u->mapping_offsets, &m->by_offset, offset_key(mapping, index));
    if (page)
        hash_add(u->mapping_pages, &m->by_page, (unsigned long)page);
    u->mapping_count++;
out:
    return ret;
}

int idax_prepare_mapping(struct idax_upper *u, struct address_space *mapping,
                          pgoff_t index, u64 logical, u64 cookie,
                          struct idax_mapping **slot)
{
    struct idax_mapping *m;
    int ret = idax_track_locked(u, mapping, index, NULL, logical);
    if (ret)
        return ret;
    hash_for_each_possible(u->mapping_offsets, m, by_offset, offset_key(mapping, index)) {
        if (m->inode != mapping->host || m->index != index || m->page)
            continue;
        idax_unprepare_mapping(slot);
        clear_prepared(m);
        m->logical = logical;
        m->cookie = cookie;
        m->prepared_slot = slot;
        *slot = m;
        break;
    }
    return 0;
}

int idax_track_prepared(struct idax_upper *u, struct address_space *mapping,
                         pgoff_t index, struct page *page, u64 logical,
                         u64 cookie, struct idax_mapping **slot)
{
    struct idax_mapping *m = *slot;
    lockdep_assert_held(&u->mapping_lock);
    lockdep_assert_held_write(&u->lock);
    if (!m || m->inode != mapping->host || m->index != index ||
        m->logical != logical || m->cookie != cookie || m->page) {
        u->transition.registry_fallback++;
        return idax_track_locked(u, mapping, index, page, logical);
    }
    if (u->mapping_frozen)
        return -EBUSY;
#ifdef CONFIG_FAULT_INJECTION
    if (READ_ONCE(track_fail_after) >= 0 && !track_fail_after--)
        return -ENOMEM;
#endif
    clear_prepared(m);
    m->page = page;
    hash_add(u->mapping_pages, &m->by_page, (unsigned long)page);
    u->transition.registry_ready++;
    return 0;
}

int idax_track(struct idax_upper *u, struct address_space *mapping,
               pgoff_t index, struct page *page, u64 logical)
{
    int ret;
    mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    ret = idax_track_locked(u, mapping, index, page, logical);
    if (!ret && page)
        idax_upper_retain(u, logical);
    idax_upper_unlock(u);
    mutex_unlock(&u->mapping_lock);
    return ret;
}

static void retire_mapping(struct idax_upper *u, struct idax_mapping *m,
                           struct list_head *retired)
{
    clear_prepared(m);
    dax_idax_remove(m->inode->i_mapping, m->index, m->page);
    if (hash_hashed(&m->by_offset))
        hash_del(&m->by_offset);
    hash_del(&m->by_page);
    if (u->mapping_rightmost == &m->order)
        u->mapping_rightmost = rb_prev(&m->order);
    rb_erase(&m->order, &u->mapping_order);
    list_move_tail(&m->node, retired);
    u->mapping_count--;
}

/* gate -> registry -> upper. A native PTE or GUP pin keeps a folio reference;
 * after the last reference disappears the gate excludes a new private fault.
 * Remove every registry alias before allowing the folio to be replaced. */
static bool release_mapping(struct idax_upper *u, struct idax_mapping *m,
                            struct list_head *retired)
{
    struct idax_mapping *alias;
    struct hlist_node *next;
    struct page *page = m->page;

    u->lazy_scanned++;
    if (!page) {
        retire_mapping(u, m, retired);
        return true;
    }
    if (!idax_upper_unretain(u, m->logical, page))
        return false;
    hash_for_each_possible_safe(u->mapping_pages, alias, next, by_page,
                                (unsigned long)page)
        if (alias->page == page)
            retire_mapping(u, alias, retired);
    return true;
}

static void free_retired(struct list_head *retired)
{
    struct idax_mapping *m, *next;
    list_for_each_entry_safe(m, next, retired, node) {
        list_del(&m->node);
        forget_aliases(m);
        iput(m->inode);
        kfree(m);
    }
}

/* invalidate_lock excludes faults while a writer cleans a file with no VMA.
 * Native pins retain their registry entry until their references disappear. */
void idax_untrack_range(struct idax_upper *u, struct address_space *mapping,
                        pgoff_t first, pgoff_t count)
{
    pgoff_t index;
    LIST_HEAD(retired);
    lockdep_assert_held_write(&mapping->invalidate_lock);
    mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    for (index = first; index - first < count; index++) {
        struct idax_mapping *m;
        hash_for_each_possible(u->mapping_offsets, m, by_offset, offset_key(mapping, index)) {
            if (m->inode == mapping->host && m->index == index) {
                u64 before = u->mapping_count;
                release_mapping(u, m, &retired);
                u->file_stats.stale_registrations += before - u->mapping_count;
                break;
            }
        }
    }
    idax_upper_unlock(u);
    mutex_unlock(&u->mapping_lock);
    free_retired(&retired);
}

void idax_cancel_prepared_mappings(struct idax_upper *u, u64 start, u64 length)
{
    struct idax_mapping *m, *next;
    LIST_HEAD(retired);

    mutex_lock(&u->mapping_reclaim_lock);
    mutex_lock(&u->mapping_lock);
    list_for_each_entry_safe(m, next, &u->mappings, node)
        if (!m->page && m->logical >= start && m->logical - start < length)
            retire_mapping(u, m, &retired);
    mutex_unlock(&u->mapping_lock);
    free_retired(&retired);
    mutex_unlock(&u->mapping_reclaim_lock);
}

static void prune_legacy(struct idax_upper *u)
{
    struct idax_mapping *m, *next;
    LIST_HEAD(retired);
    mutex_lock(&u->mapping_reclaim_lock);
    mutex_lock(&u->mapping_lock);
    if (!u->mapping_frozen) {
        list_for_each_entry_safe(m, next, &u->mappings, node) {
            struct address_space *mapping = m->inode->i_mapping;
            bool mapped;
            i_mmap_lock_read(mapping);
            mapped = mapping_mapped(mapping);
            i_mmap_unlock_read(mapping);
            if (!mapped)
                retire_mapping(u, m, &retired);
        }
    }
    mutex_unlock(&u->mapping_lock);
    free_retired(&retired);
    mutex_unlock(&u->mapping_reclaim_lock);
}

unsigned int idax_reclaim_mappings(struct idax_upper *u, bool force)
{
    struct idax_candidate *c = NULL, *candidate;
    unsigned int remaining = clamp_t(unsigned int, reclaim_batch_pages, 64, 8192);
    unsigned int released = 0, scanned = 0;
    unsigned long flags;
    bool high, ready;
    LIST_HEAD(retired);

    if (!u || !u->resident || READ_ONCE(u->quiesced))
        return 0;
    if (!lazy_reclaim) {
        if (!force)
            prune_legacy(u);
        return 0;
    }
    /* iput below may enter pressure writeback. That nested attempt leaves
     * reclamation to its outer owner; unmount still waits for all iputs. */
    if (force) {
        if (!mutex_trylock(&u->mapping_reclaim_lock))
            return 0;
    } else {
        mutex_lock(&u->mapping_reclaim_lock);
    }
    idax_upper_lock(u);
    if (u->resident_count >= div_u64(u->capacity * 85, 100))
        u->reclaim_pressure = true;
    else if (u->resident_count <= div_u64(u->capacity * 70, 100))
        u->reclaim_pressure = false;
    high = u->reclaim_pressure;
    idax_upper_unlock(u);
    spin_lock_irqsave(&u->candidate_lock, flags);
    ready = force || high || u->reclaim_overflow ||
        u->lazy_candidate_pages >= max_t(u64, reclaim_min_pages, u->capacity / 8);
    if (force || high || u->reclaim_overflow) {
        u->reclaim_scan_remaining = max_t(u64, u->reclaim_scan_remaining,
                                          READ_ONCE(u->mapping_count));
        u->reclaim_overflow = false;
    }
    spin_unlock_irqrestore(&u->candidate_lock, flags);
    if (!ready && !u->reclaim_scan_remaining)
        goto out;

    while (remaining) {
        unsigned int n = min(remaining, 64U), i;

        if (!u->reclaim_scan_remaining && !c) {
            spin_lock_irqsave(&u->candidate_lock, flags);
            list_for_each_entry(candidate, &u->reclaim_candidates, node) {
                if (!force && !high && time_before(jiffies, candidate->ready))
                    continue;
                c = candidate;
                list_del(&c->node);
                u->lazy_candidate_pages -= c->last - c->first + 1;
                break;
            }
            spin_unlock_irqrestore(&u->candidate_lock, flags);
            if (!c)
                break;
        }

        down_write(u->fault_gate);
        mutex_lock(&u->mapping_lock);
        idax_upper_lock(u);
        if (u->quiesced || u->mapping_frozen) {
            idax_upper_unlock(u);
            mutex_unlock(&u->mapping_lock);
            up_write(u->fault_gate);
            break;
        }
        for (i = 0; i < n; i++) {
            struct idax_mapping *m;
            if (u->reclaim_scan_remaining) {
                if (list_empty(&u->mappings)) {
                    u->reclaim_scan_remaining = 0;
                    break;
                }
                m = list_first_entry(&u->mappings, struct idax_mapping, node);
                u->reclaim_scan_remaining--;
                if (release_mapping(u, m, &retired))
                    released++;
                else {
                    list_move_tail(&m->node, &u->mappings);
                    /* Detached offsets have no later close notification.
                     * Retry their native references in a bounded pass. */
                    if (!hash_hashed(&m->by_offset))
                        request_mapping_scan(u);
                }
            } else if (c) {
                hash_for_each_possible(u->mapping_offsets, m, by_offset,
                                        offset_key(c->inode->i_mapping, c->next)) {
                    if (m->inode != c->inode || m->index != c->next)
                        continue;
                    if (release_mapping(u, m, &retired))
                        released++;
                    else
                        c->retry = true;
                    break;
                }
                if (c->next++ == c->last) {
                    i++;
                    break;
                }
            } else {
                break;
            }
        }
        idax_upper_unlock(u);
        mutex_unlock(&u->mapping_lock);
        up_write(u->fault_gate);
        scanned += i;
        remaining -= i;
        /* iput may issue filesystem I/O; no gate or metadata lock is held. */
        free_retired(&retired);
        if (c && c->next > c->last) {
            if (c->retry) {
                c->next = c->first;
                c->retry = false;
                c->ready = jiffies + msecs_to_jiffies(reclaim_delay_ms);
                break;
            }
            iput(c->inode);
            kfree(c);
            c = NULL;
            spin_lock_irqsave(&u->candidate_lock, flags);
            u->candidate_count--;
            spin_unlock_irqrestore(&u->candidate_lock, flags);
        }
        cond_resched();
    }
    if (c) {
        spin_lock_irqsave(&u->candidate_lock, flags);
        list_add_tail(&c->node, &u->reclaim_candidates);
        u->lazy_candidate_pages += c->last - c->first + 1;
        spin_unlock_irqrestore(&u->candidate_lock, flags);
    }
    if (scanned) {
        idax_upper_lock(u);
        u->lazy_batches++;
        idax_upper_unlock(u);
    }
out:
    mutex_unlock(&u->mapping_reclaim_lock);
    return released;
}

void idax_forget_candidates(struct idax_upper *u)
{
    struct idax_candidate *c, *next;
    unsigned long flags;
    LIST_HEAD(retired);
    if (!u)
        return;
    mutex_lock(&u->mapping_reclaim_lock);
    spin_lock_irqsave(&u->candidate_lock, flags);
    list_splice_init(&u->reclaim_candidates, &retired);
    u->candidate_count = 0;
    u->lazy_candidate_pages = 0;
    u->reclaim_overflow = false;
    u->reclaim_scan_remaining = 0;
    spin_unlock_irqrestore(&u->candidate_lock, flags);
    list_for_each_entry_safe(c, next, &retired, node) {
        iput(c->inode);
        kfree(c);
    }
    mutex_unlock(&u->mapping_reclaim_lock);
}

void idax_upper_reclaim_stats(struct idax_upper *u, struct idax_reclaim_stats *s)
{
    struct idax_candidate *c;
    unsigned long flags, oldest = jiffies;
    down_read(&u->lock);
    s->lazy_scanned = u->lazy_scanned;
    s->lazy_released = u->lazy_released;
    s->lazy_batches = u->lazy_batches;
    up_read(&u->lock);
    spin_lock_irqsave(&u->candidate_lock, flags);
    s->lazy_candidates = u->lazy_candidates;
    s->lazy_candidate_pages = u->lazy_candidate_pages;
    s->lazy_overflows = u->lazy_overflows;
    list_for_each_entry(c, &u->reclaim_candidates, node)
        if (time_before(c->queued, oldest))
            oldest = c->queued;
    s->lazy_oldest_ms = jiffies_to_msecs(jiffies - oldest);
    spin_unlock_irqrestore(&u->candidate_lock, flags);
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

/* PREPARE drains unreferenced registrations before freeze. Native folio
 * references include all forked PTEs and in-flight users, including TLB teardown.
 * The fault gate keeps a new registration from replacing a reclaimed PFN. */
static void prune_mappings(struct idax_upper *u, bool unlinked)
{
    u64 remaining;
    LIST_HEAD(retired);
    if (!u || !u->resident)
        return;
    if (!lazy_reclaim && !unlinked) {
        prune_legacy(u);
        return;
    }
    mutex_lock(&u->mapping_reclaim_lock);
    down_write(u->fault_gate);
    mutex_lock(&u->mapping_lock);
    idax_upper_lock(u);
    remaining = u->mapping_count;
    while (!u->mapping_frozen && remaining-- && !list_empty(&u->mappings)) {
        struct idax_mapping *m = list_first_entry(&u->mappings,
                                                  struct idax_mapping, node);
        if ((unlinked && READ_ONCE(m->inode->i_nlink)) ||
            !release_mapping(u, m, &retired))
            list_move_tail(&m->node, &u->mappings);
    }
    idax_upper_unlock(u);
    mutex_unlock(&u->mapping_lock);
    up_write(u->fault_gate);
    free_retired(&retired);
    mutex_unlock(&u->mapping_reclaim_lock);
}

void idax_prune(struct idax_upper *u)
{
    prune_mappings(u, false);
}

/* Caller excludes new private PTE insertion with the view's fault gate.
 * Native rmap handles forked shared aliases, PTE locks, notifiers and TLBs;
 * anonymous COW pages do not match this PFN. No invalidate_lock is acquired. */
void idax_wrprotect(struct idax_upper *u, struct page *page)
{
    struct idax_mapping *m;
    mutex_lock(&u->mapping_lock);
    hash_for_each_possible(u->mapping_pages, m, by_page, (unsigned long)page)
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
    /* Closed, deleted files must finish eviction before ext4 is frozen.
     * A deferred handoff keeps live caches, but must release these inode
     * references together with the unlinked file cache in quiesce. */
    prune_mappings(u, u->lazy_handoff);
    mutex_lock(&u->mapping_lock);
    u->mapping_frozen = true;
    mutex_unlock(&u->mapping_lock);
    /* Never hold the registry lock while acquiring mapping locks: a fault
     * takes invalidate_lock before registering its private offset. The frozen
     * registry cannot grow/change until ABORT or the old upper is retired. */
    /* All fallible capture/pin checks precede revoking any PTE. */
    list_for_each_entry(m, &u->mappings, node) {
        struct address_space *mapping = m->inode->i_mapping;
        if (!m->page)
            continue;
        forget_aliases(m);
        if (folio_maybe_dma_pinned(page_folio(m->page)) ||
            (u->pool_dev && page_ref_count(m->page) > folio_mapcount(page_folio(m->page)) + 1)) {
            ret = -EBUSY;
            break;
        }
        if (!u->lazy_handoff) {
            i_mmap_lock_read(mapping);
            ret = walk_page_mapping(mapping, m->index, 1, &capture_ops, m);
            i_mmap_unlock_read(mapping);
        }
        if (ret)
            break;
        (*scanned)++;
    }
    if (!ret) {
        struct address_space *mapping = NULL;
        pgoff_t first = 0, last = 0;
        struct rb_node *node;

        if (u->pool_dev) {
            unsigned long pfn = 0;
            /* The upper reference keeps each FS_DAX page alive while the
             * source index takes over. Contiguous file/PFN runs share rmap
             * and notifier work, retaining the batching from earlier cuts. */
            down_write(u->fault_gate);
            for (node = rb_first(&u->mapping_order); node; node = rb_next(node)) {
                m = rb_entry(node, struct idax_mapping, order);
                if (!m->page)
                    continue;
                if (mapping == m->inode->i_mapping && m->index == last + 1 &&
                    page_to_pfn(m->page) == pfn + m->index - first) {
                    last = m->index;
                    continue;
                }
                if (mapping)
                    mapping_wrprotect_range(mapping, first, pfn, last - first + 1);
                mapping = m->inode->i_mapping;
                first = last = m->index;
                pfn = page_to_pfn(m->page);
            }
            if (mapping)
                mapping_wrprotect_range(mapping, first, pfn, last - first + 1);
            up_write(u->fault_gate);
            return 0;
        }

        /* Consecutive private offsets of one file share one native unmap:
         * notifier and TLB work is batched without touching an intervening
         * shared offset. The captured aliases still retain page identity. */
        for (node = rb_first(&u->mapping_order); node; node = rb_next(node)) {
            m = rb_entry(node, struct idax_mapping, order);
            if (!m->page)
                continue;
            if (mapping == m->inode->i_mapping && m->index <= last + 1) {
                last = max(last, m->index);
                continue;
            }
            if (mapping) {
                filemap_invalidate_lock(mapping);
                unmap_mapping_range(mapping, (loff_t)first << PAGE_SHIFT,
                                    (loff_t)(last - first + 1) << PAGE_SHIFT, 0);
                filemap_invalidate_unlock(mapping);
            }
            mapping = m->inode->i_mapping;
            first = last = m->index;
        }
        if (mapping) {
            filemap_invalidate_lock(mapping);
            unmap_mapping_range(mapping, (loff_t)first << PAGE_SHIFT,
                                (loff_t)(last - first + 1) << PAGE_SHIFT, 0);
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
    mutex_lock(&u->mapping_reclaim_lock);
    mutex_lock(&u->mapping_lock);
    list_splice_init(&u->mappings, &retired);
    hash_init(u->mapping_offsets);
    hash_init(u->mapping_pages);
    u->mapping_count = 0;
    u->mapping_order = RB_ROOT;
    u->mapping_rightmost = NULL;
    mutex_unlock(&u->mapping_lock);
    list_for_each_entry_safe(m, next, &retired, node) {
        dax_idax_remove(m->inode->i_mapping, m->index, m->page);
        clear_prepared(m);
        list_del(&m->node);
        forget_aliases(m);
        iput(m->inode);
        kfree(m);
    }
    mutex_unlock(&u->mapping_reclaim_lock);
}

void idax_drop_indexes(struct idax_upper *u)
{
    struct idax_mapping *m;
    mutex_lock(&u->mapping_lock);
    list_for_each_entry(m, &u->mappings, node)
        dax_idax_remove(m->inode->i_mapping, m->index, m->page);
    mutex_unlock(&u->mapping_lock);
}
