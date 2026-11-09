// SPDX-License-Identifier: GPL-2.0-only
/* Persistent chunk directory; only new members enter the cut's tail. */
#include <linux/file.h>
#include <linux/delay.h>
#include <linux/moduleparam.h>
#include <linux/uaccess.h>
#include "view.h"
#include "protocol.h"
#include "handoff.h"

static unsigned int retire_delay_ms;
module_param(retire_delay_ms, uint, 0644);
MODULE_PARM_DESC(retire_delay_ms, "Retirement boundary test delay");

void idax_release_chunks(struct idax_view *v)
{
    struct idax_map_chunk *c;
    unsigned long index;
    xa_for_each(&v->chunks, index, c)
        if (refcount_dec_and_test(&c->refs)) kfree(c);
    xa_destroy(&v->chunks);
}
static void release(struct idax_view *p)
{
    unsigned i;
    if (!p) return;
    mutex_lock(&p->dev->lock);
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        struct idax_extent e = { .binding = i, .generation = p->bindings[i].generation };
        if (p->bindings[i].pages && !test_bit(i, p->pending_bindings))
            WARN_ON(idax_binding_ref(p->dev, &e, false));
    }
    mutex_unlock(&p->dev->lock);
    idax_release_chunks(p);
    idax_upper_close(p->upper);
    kvfree(p->bindings);
    kfree(p);
}
void idax_cancel_stage(struct idax_view *v)
{
    release(v->candidate);
    v->candidate = NULL;
    v->staged_revision = 0;
    idax_upper_reset_registration(v->upper);
}
void idax_retire_work(struct work_struct *work)
{
    struct idax_view *v = container_of(work, struct idax_view, retire_work);
    u64 start = ktime_get_ns();
    if (retire_delay_ms) msleep(retire_delay_ms);
    release(v->retired_view);
    v->retired_view = NULL;
    v->retire_ns = ktime_get_ns() - start;
}
static int begin(struct idax_view *v)
{
    struct idax_view *p;
    struct idax_map_chunk *c;
    unsigned long index;
    unsigned i;
    int ret = -ENOMEM;
    p = kzalloc(sizeof(*p), GFP_KERNEL);
    if (!p) return -ENOMEM;
    p->dev = v->dev;
    xa_init(&p->chunks);
    p->bindings = kvcalloc(IDAX_MAX_BINDINGS, sizeof(*p->bindings), GFP_KERNEL);
    if (!p->bindings) { kfree(p); return -ENOMEM; }
    ret = 0;
    /* Active references retain each shared chunk while we clone its directory. */
    xa_for_each(&v->chunks, index, c) {
        ret = xa_err(xa_store(&p->chunks, index, c, GFP_KERNEL));
        if (ret) goto fail;
        refcount_inc(&c->refs);
    }
    mutex_lock(&v->dev->lock);
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        struct idax_extent e = { .binding = i, .generation = v->bindings[i].generation };
        if (!v->bindings[i].pages) continue;
        ret = idax_binding_ref(v->dev, &e, true);
        if (ret) break;
        p->bindings[i] = v->bindings[i];
    }
    mutex_unlock(&v->dev->lock);
    if (ret) goto fail;
    v->candidate = p;
    return 0;
fail:
    release(p);
    return ret;
}
struct update { unsigned long index; struct idax_map_chunk *chunk; };
int idax_stage(struct idax_view *v, struct idax_checkpoint *a)
{
    struct idax_stage_range *r;
    struct idax_view *p;
    struct update *updates;
    struct idax_binding_usage *counts, *checked;
    DECLARE_BITMAP(acquired, IDAX_MAX_BINDINGS);
    DECLARE_BITMAP(seen, IDAX_MAX_BINDINGS);
    unsigned i, n = 0, capacity = 0;
    u64 end = 0, added, registered = 0;
    int ret = -EINVAL;
    if (!v->upper || !v->upper->resident || a->generation != v->generation + 1 ||
        v->checkpoint_state > 2 || !a->scanned_inodes ||
        a->scanned_inodes < v->staged_revision || a->count > IDAX_MAX_EXTENTS)
        return -EINVAL;
    flush_work(&v->retire_work);
    if (a->scanned_inodes == v->staged_revision && !a->count) { v->tail_pages = v->tail_chunks = 0; return 0; }
    if (!v->candidate) {
        if (!v->checkpoint_state) idax_prune(v->upper);
        ret = begin(v); if (ret) return ret;
    }
    p = v->candidate;
    r = vmemdup_array_user(u64_to_user_ptr(a->entries), a->count, sizeof(*r));
    if (IS_ERR(r)) return PTR_ERR(r);
    checked = kvcalloc(IDAX_MAX_BINDINGS, sizeof(*checked), GFP_KERNEL);
    if (!checked) { ret = -ENOMEM; goto free_ranges; }
    bitmap_zero(seen, IDAX_MAX_BINDINGS);
    ret = -EINVAL;
    for (i = 0; i < a->count; i++) {
        struct idax_extent *e = &r[i].extent;
        struct idax_binding_usage *b;
        u64 start, length, physical;
        if (e->logical < end || !e->length || e->logical >= v->length ||
            e->length > v->length - e->logical || e->binding >= IDAX_MAX_BINDINGS ||
            !PAGE_ALIGNED(e->logical | e->offset | e->length | r[i].physical)) goto free_ranges;
        /* Metadata is immutable within a binding generation. Sample it once
         * per STAGE call, then check every logical/physical range against that
         * snapshot. Random logical writes often share one physical binding. */
        b = &checked[e->binding];
        if (!test_and_set_bit(e->binding, seen)) {
            b->start = idax_binding_read(v->dev, e->binding, IDAX_OFFSET);
            b->length = idax_binding_read(v->dev, e->binding, IDAX_LENGTH);
            b->file_offset = idax_binding_read(v->dev, e->binding, IDAX_FILE_OFFSET);
            b->generation = idax_binding_read(v->dev, e->binding, IDAX_GENERATION);
            b->layer = idax_binding_read(v->dev, e->binding, IDAX_LAYER);
        }
        start = b->start;
        length = b->length;
        physical = b->file_offset;
        if (b->generation != e->generation || b->layer != a->sealed_layer ||
            e->offset < start || e->offset - start >= length || e->length > length - (e->offset - start) ||
            physical + e->offset - start != r[i].physical) goto free_ranges;
        end = e->logical + e->length;
        capacity += ((end - 1) >> 18) - (e->logical >> 18) + 1;
    }
    updates = kvcalloc(capacity ?: 1, sizeof(*updates), GFP_KERNEL);
    counts = kvmemdup(p->bindings, IDAX_MAX_BINDINGS * sizeof(*counts), GFP_KERNEL);
    if (!updates || !counts) { ret = -ENOMEM; goto free_updates; }
    bitmap_zero(acquired, IDAX_MAX_BINDINGS);
    if (v->upper->pool_dev) {
        u64 slot = v->upper->pool_binding;
        checked[slot] = (struct idax_binding_usage) {
            .start = v->upper->pool_start, .length = v->upper->pool_length,
            .generation = v->upper->pool_generation,
            .layer = idax_binding_read(v->dev, slot, IDAX_LAYER),
        };
    }
    for (i = 0; i < a->count; i++) {
        struct idax_extent e = r[i].extent;
        u64 off;
        if (v->upper->pool_dev) {
            e.binding = v->upper->pool_binding;
            e.generation = v->upper->pool_generation;
            e.offset = v->upper->pool_start + e.logical;
        }
        for (off = 0; off < r[i].extent.length; off += PAGE_SIZE) {
            unsigned long chunk_index = e.logical >> 18;
            unsigned page = (e.logical >> PAGE_SHIFT) & 63;
            struct idax_map_chunk *c;
            const struct idax_extent *old;
            struct idax_binding_usage *b;
            if (!n || updates[n - 1].index != chunk_index) {
                struct idax_map_chunk *shared = xa_load(&p->chunks, chunk_index);
                c = shared ? kmemdup(shared, sizeof(*c), GFP_KERNEL) : kzalloc(sizeof(*c), GFP_KERNEL);
                if (!c) { ret = -ENOMEM; goto rollback; }
                refcount_set(&c->refs, 1);
                updates[n++] = (struct update) { chunk_index, c };
                ret = xa_reserve(&p->chunks, chunk_index, GFP_KERNEL);
                if (ret) goto rollback;
            }
            c = updates[n - 1].chunk;
            old = c->members & BIT_ULL(page) ? &c->pages[page] : idax_lookup(v, e.logical);
            if (!old) { ret = -ENXIO; goto rollback; }
            if (old->binding != U64_MAX) {
                if (!counts[old->binding].pages) { ret = -EINVAL; goto rollback; }
                counts[old->binding].pages--;
            }
            b = &counts[e.binding];
            if (b->pages && b->generation != e.generation) { ret = -ESTALE; goto rollback; }
            b->generation = e.generation;
            b->pages++;
            if (!(c->members & BIT_ULL(page)) || old->binding != e.binding || old->generation != e.generation)
                registered++;
            e.length = PAGE_SIZE;
            c->pages[page] = e;
            c->members |= BIT_ULL(page);
            e.logical += PAGE_SIZE;
            e.offset += PAGE_SIZE;
        }
    }
    /* Binding references are per source range, never per logical page. */
    mutex_lock(&v->dev->lock);
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        struct idax_binding_usage *b = &counts[i];
        struct idax_extent e = { .binding = i, .generation = b->generation };
        if (!b->pages || p->bindings[i].pages) continue;
        b->start = checked[i].start;
        b->length = checked[i].length;
        b->layer = checked[i].layer;
        b->source_generation = a->generation;
        b->file_offset = checked[i].file_offset;
        if (idax_binding_read(v->dev, i, IDAX_READY)) {
            ret = idax_binding_ref(v->dev, &e, true);
            if (ret) break;
            set_bit(i, acquired);
        }
    }
    mutex_unlock(&v->dev->lock);
    if (ret) goto rollback;
    ret = idax_upper_register(v->upper, r, a->count, &added);
    if (ret) goto rollback;
    for (i = 0; i < n; i++) {
        struct idax_map_chunk *old = xa_store(&p->chunks, updates[i].index, updates[i].chunk, GFP_NOWAIT);
        BUG_ON(xa_is_err(old));
        if (old && refcount_dec_and_test(&old->refs)) kfree(old);
        updates[i].chunk = NULL;
    }
    mutex_lock(&v->dev->lock);
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        struct idax_extent e = { .binding = i, .generation = p->bindings[i].generation };
        if (p->bindings[i].pages && !counts[i].pages && !test_bit(i, p->pending_bindings))
            WARN_ON(idax_binding_ref(v->dev, &e, false));
        if (counts[i].pages && !p->bindings[i].pages && !test_bit(i, acquired))
            set_bit(i, p->pending_bindings);
        if (!counts[i].pages) clear_bit(i, p->pending_bindings);
    }
    mutex_unlock(&v->dev->lock);
    memcpy(p->bindings, counts, IDAX_MAX_BINDINGS * sizeof(*counts));
    p->registered_pages += registered;
    v->tail_pages = registered;
    v->tail_chunks = n;
    v->staged_revision = a->scanned_inodes;
    goto free_updates;
rollback:
    mutex_lock(&v->dev->lock);
    for_each_set_bit(i, acquired, IDAX_MAX_BINDINGS) {
        struct idax_extent e = { .binding = i, .generation = counts[i].generation };
        WARN_ON(idax_binding_ref(v->dev, &e, false));
    }
    mutex_unlock(&v->dev->lock);
free_updates:
    if (updates) for (i = 0; i < n; i++) kfree(updates[i].chunk);
    kvfree(updates);
    kvfree(counts);
free_ranges:
    kvfree(checked);
    kvfree(r);
    return ret;
}
int idax_activate(struct idax_view *v, struct idax_checkpoint *a)
{
    struct idax_view *p = v->candidate;
    struct idax_upper *fresh;
    struct file *file;
    void *head;
    unsigned i;
    dev_t dev;
    int ret = 0;
    if (v->checkpoint_state == 3) return 0;
    if (v->checkpoint_state == 2 && !p && !v->upper->count && !a->count && !a->scanned_inodes) {
        ret = begin(v);
        if (ret) return ret;
        p = v->candidate;
    }
    if (v->checkpoint_state != 2 || !p || p->registered_pages != v->upper->count ||
        a->scanned_inodes != v->staged_revision || a->count != v->upper->count) return -ESTALE;
    mutex_lock(&v->dev->lock);
    for_each_set_bit(i, p->pending_bindings, IDAX_MAX_BINDINGS) {
        struct idax_extent e = { .binding = i, .generation = p->bindings[i].generation };
        ret = idax_binding_ref(v->dev, &e, true);
        if (ret) break;
        clear_bit(i, p->pending_bindings);
    }
    mutex_unlock(&v->dev->lock);
    if (ret) return ret;
    if (v->upper->pool_dev && (idax_binding_read(v->dev, v->upper->pool_binding,
                                                IDAX_FLAGS) & IDAX_BINDING_WRITABLE))
        return -EBUSY;
    file = fget(a->fd);
    if (!file) return -EBADF;
    if (!S_ISBLK(file_inode(file)->i_mode) || !(file->f_mode & FMODE_WRITE)) { fput(file); return -EINVAL; }
    dev = file_inode(file)->i_rdev;
    fput(file);
    if (MAJOR(dev) == v->dev->major) return -EINVAL;
    fresh = idax_upper_open(dev, v->length >> PAGE_SHIFT);
    if (IS_ERR(fresh)) return PTR_ERR(fresh);
    fresh->fault_gate = &v->fault_gate;
    fresh->view = v;
    ret = idax_upper_resident(fresh, v->upper->capacity);
    if (ret) { idax_upper_close(fresh); return ret; }
    mutex_lock(&v->upper_lifetime);
    p->upper = v->upper;
    v->upper = fresh;
    mutex_unlock(&v->upper_lifetime);
    head = v->chunks.xa_head;
    v->chunks.xa_head = p->chunks.xa_head;
    p->chunks.xa_head = head;
    swap(v->bindings, p->bindings);
    v->retired_bytes = p->upper->resident_count * PAGE_SIZE;
    v->retired_view = p;
    v->candidate = NULL;
    v->staged_revision = 0;
    v->generation = a->generation;
    v->checkpoint_state = 3;
    return 0;
}
