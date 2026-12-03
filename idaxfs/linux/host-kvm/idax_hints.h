/* SPDX-License-Identifier: GPL-2.0-only */
/* Previously requested immutable ranges. These coordinates retain no pages,
 * files or source references. Mutators hold slots_lock; faults copy bounds
 * under the cache lock. Replacement and source retirement remove old hints. */
#ifndef KVM_IDAX_HINTS_H
#define KVM_IDAX_HINTS_H
#include <linux/rbtree.h>
#include <linux/slab.h>

#define IDAX_HINT_LIMIT 4096

/* Snapshot only bounded coordinates, oldest first. No body, file or page
 * reference is exported. The VM is paused by the migration caller. */
static inline int idax_hint_export(struct kvm *kvm, u64 (*rows)[4], unsigned int capacity)
{
    struct kvm_idax_hint_cache *c = &kvm->arch.idax_hints;
    struct kvm_idax_hint *h;
    unsigned int n = 0;
    lockdep_assert_held(&kvm->slots_lock);
    spin_lock(&c->lock);
    if (capacity < c->count) {
        spin_unlock(&c->lock);
        return -ENOSPC;
    }
    list_for_each_entry(h, &c->fifo, fifo) {
        rows[n][0] = h->index; rows[n][1] = h->generation;
        rows[n][2] = h->first; rows[n][3] = h->end;
        n++;
    }
    spin_unlock(&c->lock);
    return n;
}

static inline void idax_hints_init(struct kvm_idax_hint_cache *c)
{
    spin_lock_init(&c->lock);
    c->ranges = RB_ROOT;
    INIT_LIST_HEAD(&c->fifo);
    c->lower = ~(gfn_t)0;
}

static inline struct kvm_idax_hint *idax_hint_lower(struct kvm_idax_hint_cache *c,
                                                   gfn_t first, bool adjacent)
{
    struct rb_node *node = c->ranges.rb_node;
    struct kvm_idax_hint *found = NULL;
    while (node) {
        struct kvm_idax_hint *h = rb_entry(node, struct kvm_idax_hint, node);
        if (h->end < first || (!adjacent && h->end == first)) node = node->rb_right;
        else { found = h; node = node->rb_left; }
    }
    return found;
}

static inline void idax_hint_detach(struct kvm_idax_hint_cache *c,
                                    struct kvm_idax_hint *h)
{
    rb_erase(&h->node, &c->ranges);
    list_del(&h->fifo);
    c->bytes -= ksize(h);
    c->count--;
    if (!c->count) {
        WRITE_ONCE(c->lower, ~(gfn_t)0);
        WRITE_ONCE(c->upper, 0);
    }
}

static inline int idax_hint_remember(struct kvm *kvm, u64 index, u64 generation,
                                     gfn_t first, gfn_t end, bool join_adjacent)
{
    struct kvm_idax_hint_cache *c = &kvm->arch.idax_hints;
    struct kvm_idax_hint *h, *fresh = NULL, *keep = NULL;
    struct rb_node **link, *parent = NULL, *next;
    bool reusable;

    lockdep_assert_held(&kvm->slots_lock);
    spin_lock(&c->lock);
    h = idax_hint_lower(c, first, join_adjacent);
    if (h && h->index == index && h->generation == generation &&
        h->first <= first && h->end >= end) {
        list_move_tail(&h->fifo, &c->fifo);
        spin_unlock(&c->lock);
        return 0;
    }
    reusable = h && h->first <= end && h->index == index && h->generation == generation &&
               (join_adjacent || (h->first < end && h->end > first));
    spin_unlock(&c->lock);
    if (!reusable) {
        fresh = kmalloc(sizeof(*fresh), GFP_KERNEL_ACCOUNT);
        if (!fresh) return -ENOMEM;
    }
    spin_lock(&c->lock);
    h = idax_hint_lower(c, first, join_adjacent);
    while (h && h->first <= end) {
        next = rb_next(&h->node);
        if (h->index == index && h->generation == generation &&
            (join_adjacent || (h->first < end && h->end > first))) {
            first = min(first, h->first);
            end = max(end, h->end);
            idax_hint_detach(c, h);
            if (!keep) keep = h;
            else kfree(h);
        } else if (h->first < end && h->end > first) {
            /* Replaced coordinates lose their old preparation permission.
             * Dropping an unaffected suffix only removes a cache hint. */
            idax_hint_detach(c, h);
            kfree(h);
        }
        h = next ? rb_entry(next, struct kvm_idax_hint, node) : NULL;
    }
    if (keep) kfree(fresh);
    else keep = fresh;
    if (c->count == IDAX_HINT_LIMIT) {
        h = list_first_entry(&c->fifo, struct kvm_idax_hint, fifo);
        idax_hint_detach(c, h);
        kfree(h);
        c->evictions++;
    }
    keep->first = first; keep->end = end;
    keep->index = index; keep->generation = generation;
    link = &c->ranges.rb_node;
    while (*link) {
        parent = *link;
        h = rb_entry(parent, struct kvm_idax_hint, node);
        link = first < h->first ? &parent->rb_left : &parent->rb_right;
    }
    rb_link_node(&keep->node, parent, link);
    rb_insert_color(&keep->node, &c->ranges);
    list_add_tail(&keep->fifo, &c->fifo);
    WRITE_ONCE(c->lower, min(c->lower, first));
    WRITE_ONCE(c->upper, max(c->upper, end));
    c->bytes += ksize(keep);
    c->count++;
    c->peak = max(c->peak, c->count);
    spin_unlock(&c->lock);
    return 0;
}

static inline void idax_hint_forget(struct kvm *kvm, u64 index, u64 generation,
                                    gfn_t first, gfn_t end)
{
    struct kvm_idax_hint_cache *c = &kvm->arch.idax_hints;
    struct kvm_idax_hint *h;
    struct rb_node *next;
    spin_lock(&c->lock);
    h = idax_hint_lower(c, index < 1024 ? first : 0, false);
    while (h && (index >= 1024 || h->first < end)) {
        next = rb_next(&h->node);
        if (index >= 1024 || (h->index == index && h->generation == generation)) {
            idax_hint_detach(c, h);
            kfree(h);
        }
        h = next ? rb_entry(next, struct kvm_idax_hint, node) : NULL;
    }
    spin_unlock(&c->lock);
}

static inline unsigned int idax_hint_pages(struct kvm *kvm, gfn_t gfn)
{
    struct kvm_idax_hint_cache *c = &kvm->arch.idax_hints;
    struct rb_node *node;
    unsigned int pages = 1;
    /* RAM faults never need the source interval lock. Bounds may include
     * evicted holes; the ordered lookup still validates exact coverage. */
    if (!READ_ONCE(c->count) || gfn < READ_ONCE(c->lower) ||
        gfn >= READ_ONCE(c->upper)) return pages;
    spin_lock(&c->lock);
    node = c->ranges.rb_node;
    while (node) {
        struct kvm_idax_hint *h = rb_entry(node, struct kvm_idax_hint, node);
        if (gfn < h->first) node = node->rb_left;
        else if (gfn >= h->end) node = node->rb_right;
        else {
            pages = min_t(u64, 16, h->end - gfn);
            if (pages > 1) c->hits++;
            break;
        }
    }
    spin_unlock(&c->lock);
    return pages;
}
#endif
