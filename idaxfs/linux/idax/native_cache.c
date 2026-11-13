// SPDX-License-Identifier: GPL-2.0-only
/* Immutable XArray entries; all writable pages belong to the inode page cache. */
#include <linux/idax_native_cache.h>
#include <linux/file.h>
#include <linux/fs/super.h>
#include <linux/highmem.h>
#include <linux/uaccess.h>
#include <linux/uio.h>
#include <linux/moduleparam.h>
#include <linux/ktime.h>
#include <linux/swap.h>
#include "view.h"
#include "protocol.h"
#include "page_map.h"

/* Built-in file-cache integration uses the same XArray shadow-node accounting
 * as mm/truncate.c while switching an ordinary mapping to native entries. */
extern void workingset_update_node(struct xa_node *node);

static bool profile;
module_param(profile, bool, 0644);
/* Diagnostic-only clocks. Normal measurements keep profile disabled. */
static atomic64_t stats[10];
static atomic64_t handoff_stats[8];
enum { H_SCAN, H_KEEP_SHARED, H_PINNED, H_REGISTER_NS, H_UNMAP_NS,
       H_INVALIDATE_NS, H_INSERT_NS, H_TOTAL_NS };
enum { FULL_CALLS, COW_CALLS, PREPARE_NS, BEGIN_NS, END_NS, ALIAS_NS,
       COPY_NS, ALLOC_NS, TOTAL_NS, COW_NS };
static u64 stamp(void) { return profile ? ktime_get_ns() : 0; }
static void elapsed(unsigned n, u64 start) { if (start) atomic64_add(ktime_get_ns() - start, &stats[n]); }
static void handoff_elapsed(unsigned n, u64 start)
{
    if (start) atomic64_add(ktime_get_ns() - start, &handoff_stats[n]);
}
long idax_native_handoff_profile_ioctl(void __user *arg)
{
    struct idax_native_handoff_profile a;
    unsigned int i;
    for (i = 0; i < ARRAY_SIZE(handoff_stats); i++) a.values[i] = atomic64_read(&handoff_stats[i]);
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}
long idax_native_profile_ioctl(void __user *arg)
{
    struct idax_native_profile a;
    unsigned int i;
    for (i = 0; i < ARRAY_SIZE(stats); i++) a.values[i] = atomic64_read(&stats[i]);
    return copy_to_user(arg, &a, sizeof(a)) ? -EFAULT : 0;
}

struct native_source {
    struct idax_device *dev;
    struct idax_extent extent;
    refcount_t refs;
    struct delayed_work release;
};
struct native_entry {
    refcount_t refs;
    struct mutex lock;
    struct native_source *source;
    unsigned long pfn;
    void *write_data;
    u64 started, copy_started;
};

static void destroy_native_retire_queue(void *queue)
{
    destroy_workqueue(queue);
}

/* Descriptor removal sleeps on memory-hotplug and RCU synchronization. A
 * single ordered queue prevents many source/map jobs from each occupying a
 * system worker while waiting for the same device locks. Create it only when
 * native sources are used; ordinary-cache-only guests need no retire worker. */
static int prepare_retire_queue(struct idax_device *d)
{
    struct workqueue_struct *queue;
    int ret;
    lockdep_assert_held(&d->lock);
    if (d->native_retire_queue) return 0;
    queue = alloc_ordered_workqueue("idax-native-retire", WQ_MEM_RECLAIM);
    if (!queue) return -ENOMEM;
    ret = devm_add_action_or_reset(&d->pci->dev, destroy_native_retire_queue, queue);
    if (ret) return ret;
    d->native_retire_queue = queue;
    return 0;
}

static void native_source_release(struct work_struct *work)
{
    struct native_source *s = container_of(to_delayed_work(work), struct native_source, release);
    /* PTEs have already been revoked. Short-term GUP may still own device
     * pages; keep the backing binding until those references also leave. */
    if (idax_pages_busy(s->dev, s->extent.offset, s->extent.length)) {
        queue_delayed_work(s->dev->native_retire_queue, &s->release, msecs_to_jiffies(20));
        return;
    }
    mutex_lock(&s->dev->lock);
    WARN_ON(idax_binding_ref(s->dev, &s->extent, false));
    mutex_unlock(&s->dev->lock);
    idax_put_pages(s->dev, s->extent.offset, s->extent.length);
    kfree(s);
}

static void source_put(struct native_source *s)
{
    if (refcount_dec_and_test(&s->refs))
        queue_delayed_work(s->dev->native_retire_queue, &s->release, 0);
}
static void entry_put(struct native_entry *e)
{
    if (refcount_dec_and_test(&e->refs)) {
        source_put(e->source);
        kfree(e);
    }
}
static void *entry_value(struct native_entry *e)
{
    return xa_mk_value((unsigned long)e >> 1);
}
static struct native_entry *value_entry(void *e)
{
    return (void *)(xa_to_value(e) << 1);
}
static struct native_entry *entry_get(struct address_space *mapping, pgoff_t index)
{
    struct native_entry *e = NULL;
    void *value;
    if (!READ_ONCE(mapping->nr_shared))
        return NULL;
    xa_lock_irq(&mapping->i_pages);
    value = xa_load(&mapping->i_pages, index);
    if (xa_is_value(value)) {
        e = value_entry(value);
        refcount_inc(&e->refs);
    }
    xa_unlock_irq(&mapping->i_pages);
    return e;
}

/* Transfer the XArray's reference to a full-page writer. Faults which already
 * acquired a reference revalidate the slot under e->lock before insertion. */
static struct native_entry *entry_take(struct address_space *mapping, pgoff_t index)
{
    struct native_entry *e = NULL;
    void *value;
    xa_lock_irq(&mapping->i_pages);
    value = xa_load(&mapping->i_pages, index);
    if (xa_is_value(value)) {
        e = value_entry(value);
        __xa_erase(&mapping->i_pages, index);
        mapping->nr_shared--;
    }
    xa_unlock_irq(&mapping->i_pages);
    return e;
}

/* Called under i_pages lock, after the caller has excluded new shared faults
 * or revoked the affected PTEs. No sleeping owner work runs under that lock. */
void idax_cache_erase(struct address_space *mapping, void *value)
{
    if (!mapping_idax_native(mapping) || !xa_is_value(value))
        return;
    mapping->nr_shared--;
    entry_put(value_entry(value));
}

/* Invalidate a contiguous run once at a 256 KiB boundary. Later overwrites
 * retain the still-shared XArray entries until their own write, and skip PTE
 * work when no alias remains. The native fault-around path restores ordinary
 * folios during revisit; that complete revisit belongs to the COW budget. */
static void unmap_write_run(struct address_space *mapping, pgoff_t index)
{
    unsigned int count = 1;
    if ((index & 63) || !mapping_mapped(mapping)) return;
    xa_lock_irq(&mapping->i_pages);
    while (count < 64 && xa_is_value(xa_load(&mapping->i_pages, index + count)))
        count++;
    xa_unlock_irq(&mapping->i_pages);
    if (count >= 16) unmap_mapping_pages(mapping, index, count, false);
}

int idax_cache_write_begin(const struct kiocb *iocb, struct address_space *mapping,
    loff_t pos, unsigned len, struct folio **foliop, void **fsdata,
    int (*begin)(const struct kiocb *, struct address_space *, loff_t, unsigned, struct folio **, void **))
{
    struct native_entry *e;
    pgoff_t index = pos >> PAGE_SHIFT;
    int ret;
    u64 start = READ_ONCE(mapping->nr_shared) ? stamp() : 0, work;
    /* generic_perform_write retries a short copy with its previous fsdata.
     * ext4's non-delalloc begin does not reset that value. */
    *fsdata = NULL;
    if (!READ_ONCE(mapping->nr_shared) || len != PAGE_SIZE ||
        offset_in_page(pos) || !(e = entry_take(mapping, index)))
        return begin(iocb, mapping, pos, len, foliop, fsdata);
    mutex_lock(&e->lock);
    unmap_write_run(mapping, index);
    elapsed(PREPARE_NS, start);
    work = stamp();
    /* Native write_begin allocates and locks an ordinary, non-uptodate folio.
     * It can skip old-block reads for a complete overwrite. Keep old PTEs and
     * the source alive until write_end; readers of the new folio wait for its
     * lock. Short copies use ext4's normal non-uptodate retry/error handling. */
    ret = begin(iocb, mapping, pos, len, foliop, fsdata);
    elapsed(BEGIN_NS, work);
    if (ret) {
        if (mapping_mapped(mapping)) unmap_mapping_pages(mapping, index, 1, false);
        mutex_unlock(&e->lock);
        entry_put(e);
    } else if (!profile && (!mapping_mapped(mapping) ||
               !folio_mapped(page_folio(pfn_to_page(e->pfn))))) {
        /* The slot is gone and faults which already got e must recheck it
         * under e->lock. With no old PTE left, write_end needs only ext4's
         * own fsdata. GUP references keep the source alive independently.
         * Profiling retains the context to time the complete copy/end span. */
        mutex_unlock(&e->lock);
        entry_put(e);
    } else {
        if (profile) atomic64_inc(&stats[FULL_CALLS]);
        e->started = start;
        e->write_data = *fsdata;
        *fsdata = entry_value(e);
        e->copy_started = stamp();
    }
    return ret;
}

int idax_cache_write_end(const struct kiocb *iocb, struct address_space *mapping,
    loff_t pos, unsigned len, unsigned copied, struct folio *folio, void *fsdata,
    int (*end)(const struct kiocb *, struct address_space *, loff_t, unsigned, unsigned, struct folio *, void *))
{
    struct native_entry *e;
    int ret;
    u64 work;
    if (!mapping_idax_native(mapping) || (unsigned long)fsdata < PAGE_SIZE || !xa_is_value(fsdata))
        return end(iocb, mapping, pos, len, copied, folio, fsdata);
    e = value_entry(fsdata);
    elapsed(COPY_NS, e->copy_started);
    folio_get(folio);
    work = stamp();
    ret = end(iocb, mapping, pos, len, copied, folio, e->write_data);
    elapsed(END_NS, work);
    work = stamp();
    if (mapping_mapped(mapping) && folio_mapped(page_folio(pfn_to_page(e->pfn)))) {
        if (ret <= 0 || !folio_test_uptodate(folio) ||
            mapping_replace_file_page_from(mapping, pos >> PAGE_SHIFT,
                folio_page(folio, 0), pfn_to_page(e->pfn)))
            unmap_mapping_pages(mapping, pos >> PAGE_SHIFT, 1, false);
    }
    elapsed(ALIAS_NS, work);
    elapsed(TOTAL_NS, e->started);
    folio_put(folio);
    mutex_unlock(&e->lock);
    entry_put(e);
    return ret;
}

int idax_cache_cow(struct address_space *mapping, pgoff_t index, gfp_t gfp)
{
    u64 start = stamp(), work;
    struct native_entry *e = entry_get(mapping, index);
    struct folio *folio;
    int ret = 0;
    void *old;
    if (!e)
        return 0;
    if (!gfpflags_allow_blocking(gfp)) { entry_put(e); return -EAGAIN; }
    work = stamp();
    folio = filemap_alloc_folio(gfp, 0, NULL);
    elapsed(ALLOC_NS, work);
    if (!folio) { entry_put(e); return -ENOMEM; }
    mutex_lock(&e->lock);
    if (xa_load(&mapping->i_pages, index) != entry_value(e))
        goto unlock;
    work = stamp();
    memcpy(folio_address(folio), page_address(pfn_to_page(e->pfn)), PAGE_SIZE);
    elapsed(COPY_NS, work);
    folio_mark_uptodate(folio);
    xa_lock_irq(&mapping->i_pages);
    old = __xa_cmpxchg(&mapping->i_pages, index, entry_value(e), NULL, GFP_NOWAIT);
    if (old == entry_value(e))
        idax_cache_erase(mapping, old);
    xa_unlock_irq(&mapping->i_pages);
    if (old != entry_value(e))
        goto unlock;
    ret = filemap_add_folio(mapping, folio, index, gfp);
    if (!ret) {
        work = stamp();
        if (mapping_mapped(mapping) && mapping_replace_file_page_from(mapping,
                index, folio_page(folio, 0), pfn_to_page(e->pfn)))
            unmap_mapping_pages(mapping, index, 1, false);
        elapsed(ALIAS_NS, work);
        folio_unlock(folio);
    } else {
        if (mapping_mapped(mapping))
            unmap_mapping_pages(mapping, index, 1, false);
        if (ret == -EEXIST)
            ret = 0; /* A normal filemap fill won; use its authoritative folio. */
    }
unlock:
    mutex_unlock(&e->lock);
    folio_put(folio);
    entry_put(e);
    if (profile) atomic64_inc(&stats[COW_CALLS]);
    elapsed(COW_NS, start);
    return ret;
}

ssize_t idax_cache_read(struct kiocb *iocb, struct iov_iter *iter)
{
    struct address_space *mapping = iocb->ki_filp->f_mapping;
    pgoff_t index = iocb->ki_pos >> PAGE_SHIFT;
    struct native_entry *e = entry_get(mapping, index);
    loff_t size;
    size_t count, copied;
    ssize_t ret = 0;
    if (!e)
        return 0;
    if (iocb->ki_flags & (IOCB_NOWAIT | IOCB_NOIO)) { entry_put(e); return -EAGAIN; }
    size = i_size_read(mapping->host);
    if (xa_load(&mapping->i_pages, index) != entry_value(e) || iocb->ki_pos >= size)
        goto out;
    count = min_t(u64, min_t(u64, iter->count, size - iocb->ki_pos), PAGE_SIZE - offset_in_page(iocb->ki_pos));
    copied = copy_to_iter(page_address(pfn_to_page(e->pfn)) + offset_in_page(iocb->ki_pos), count, iter);
    ret = copied ?: -EFAULT;
out:
    entry_put(e);
    return ret;
}

vm_fault_t idax_cache_fault(struct vm_fault *vmf)
{
    struct address_space *mapping = vmf->vma->vm_file->f_mapping;
    struct native_entry *e;
    vm_fault_t ret = 0;
    if (!READ_ONCE(mapping->nr_shared))
        return 0;
    filemap_invalidate_lock_shared(mapping);
    /* A VMA prepared before installation can be linked after the native
     * flag is published. Keep such ordinary (possibly VM_LOCKED) mappings
     * on ordinary folios; never insert a device page into their rmap/LRU
     * paths. This also handles mappings already present at installation. */
    if (!(vmf->vma->vm_flags & VM_MIXEDMAP) ||
        ((vmf->flags & FAULT_FLAG_WRITE) && !vmf->cow_page)) {
        int error = idax_cache_cow(mapping, vmf->pgoff, mapping_gfp_mask(mapping));
        ret = error ? VM_FAULT_OOM : 0;
        goto out;
    }
    e = entry_get(mapping, vmf->pgoff);
    if (!e)
        goto out;
    mutex_lock(&e->lock);
    if (vmf->pgoff >= i_size_read(mapping->host) >> PAGE_SHIFT)
        ret = VM_FAULT_SIGBUS;
    else if (xa_load(&mapping->i_pages, vmf->pgoff) == entry_value(e) && vmf->cow_page) {
        copy_highpage(vmf->cow_page, pfn_to_page(e->pfn));
        __SetPageUptodate(vmf->cow_page);
        ret = finish_fault(vmf);
        if (!ret) ret = VM_FAULT_DONE_COW;
    } else if (xa_load(&mapping->i_pages, vmf->pgoff) == entry_value(e)) {
        /* The source and pgmap owner retain the descriptor. Take a temporary
         * fault reference; the installed PTE obtains its own reference. */
        struct folio *folio = page_folio(pfn_to_page(e->pfn));
        folio_ref_inc(folio);
        ret = vmf_insert_page_mkwrite(vmf, pfn_to_page(e->pfn), false);
        folio_put(folio);
    }
    mutex_unlock(&e->lock);
    entry_put(e);
out:
    filemap_invalidate_unlock_shared(mapping);
    return ret;
}

vm_fault_t idax_cache_mkwrite(struct vm_fault *vmf)
{
    struct address_space *mapping = vmf->vma->vm_file->f_mapping;
    int ret;
    filemap_invalidate_lock_shared(mapping);
    ret = idax_cache_cow(mapping, vmf->pgoff, mapping_gfp_mask(mapping));
    filemap_invalidate_unlock_shared(mapping);
    return ret ? VM_FAULT_OOM : VM_FAULT_NOPAGE;
}

int idax_cache_materialize(struct address_space *mapping, pgoff_t start, pgoff_t end)
{
    unsigned long index = start;
    void *entry;
    int ret;
    if (!READ_ONCE(mapping->nr_shared))
        return 0;
    filemap_invalidate_lock_shared(mapping);
    while ((entry = xa_find(&mapping->i_pages, &index, end, XA_PRESENT))) {
        if (xa_is_value(entry)) {
            ret = idax_cache_cow(mapping, index, mapping_gfp_mask(mapping));
            if (ret) { filemap_invalidate_unlock_shared(mapping); return ret; }
        }
        if (index++ == ULONG_MAX)
            break;
    }
    filemap_invalidate_unlock_shared(mapping);
    return 0;
}

void idax_cache_invalidate(struct address_space *mapping, pgoff_t start, pgoff_t end)
{
    unsigned long index = start;
    void *value;
    while ((value = xa_find(&mapping->i_pages, &index, end, XA_PRESENT))) {
        struct native_entry *e;
        if (!xa_is_value(value)) goto next;
        e = entry_get(mapping, index);
        if (!e) goto next;
        mutex_lock(&e->lock);
        if (mapping_mapped(mapping))
            unmap_mapping_pages(mapping, index, 1, false);
        xa_lock_irq(&mapping->i_pages);
        value = __xa_cmpxchg(&mapping->i_pages, index, entry_value(e), NULL, GFP_NOWAIT);
        if (value == entry_value(e)) idax_cache_erase(mapping, value);
        xa_unlock_irq(&mapping->i_pages);
        mutex_unlock(&e->lock);
        entry_put(e);
next:
        if (index++ == ULONG_MAX) break;
    }
}

/* Caller supplies file-coordinate extents resolved while the filesystem is
 * quiescent. The descriptor and binding own immutable bytes; writes never
 * consult this control representation again after replacing an entry. */
long idax_native_ioctl(struct idax_device *d, void __user *arg)
{
    struct idax_native_install a;
    struct idax_extent *extents;
    struct native_source **sources = NULL;
    struct file *file;
    struct address_space *mapping;
    u64 end = 0;
    unsigned int i;
    int ret;
    u64 started = stamp(), work;
    if (copy_from_user(&a, arg, sizeof(a))) return -EFAULT;
    if (a.reserved & ~IDAX_NATIVE_HANDOFF || !a.count || a.count > IDAX_MAX_EXTENTS) return -EINVAL;
    file = fget(a.fd);
    if (!file) return -EBADF;
    mapping = file->f_mapping;
    ret = -EINVAL;
    if (!S_ISREG(file_inode(file)->i_mode) || IS_DAX(file_inode(file)) ||
        file_inode(file)->i_blkbits != PAGE_SHIFT ||
        strcmp(file_inode(file)->i_sb->s_type->name, "ext4")) goto put_file;
    if (READ_ONCE(file_inode(file)->i_sb->s_writers.frozen) != SB_FREEZE_COMPLETE) {
        ret = -EBUSY;
        goto put_file;
    }
    extents = vmemdup_array_user(u64_to_user_ptr(a.extents), a.count, sizeof(*extents));
    if (IS_ERR(extents)) { ret = PTR_ERR(extents); goto put_file; }
    sources = kcalloc(a.count, sizeof(*sources), GFP_KERNEL);
    if (!sources) { ret = -ENOMEM; goto free_extents; }
    /* Validate and register source descriptors before taking inode locks. */
    work = stamp();
    mutex_lock(&d->lock);
    ret = prepare_retire_queue(d);
    if (ret) goto unlock_device;
    for (i = 0; i < a.count; i++) {
        struct idax_extent *e = &extents[i];
        u64 base, length;
        ret = -EINVAL;
        if (e->logical < end || !e->length || !PAGE_ALIGNED(e->logical | e->offset | e->length) ||
            e->offset & IDAX_OFFSET_REPEAT || e->binding >= IDAX_MAX_BINDINGS ||
            e->logical > i_size_read(file_inode(file)) || e->length > i_size_read(file_inode(file)) - e->logical)
            goto unlock_device;
        if (!idax_binding_read(d, e->binding, IDAX_READY) ||
            idax_binding_read(d, e->binding, IDAX_FLAGS) & (IDAX_BINDING_POOL | IDAX_BINDING_WRITABLE) ||
            idax_binding_read(d, e->binding, IDAX_GENERATION) != e->generation) { ret = -ESTALE; goto unlock_device; }
        base = idax_binding_read(d, e->binding, IDAX_OFFSET);
        length = idax_binding_read(d, e->binding, IDAX_LENGTH);
        if (e->offset < base || e->offset - base >= length || e->length > length - (e->offset - base))
            goto unlock_device;
        sources[i] = kzalloc(sizeof(**sources), GFP_KERNEL);
        if (!sources[i]) { ret = -ENOMEM; goto unlock_device; }
        sources[i]->dev = d;
        sources[i]->extent = *e;
        refcount_set(&sources[i]->refs, 1);
        INIT_DELAYED_WORK(&sources[i]->release, native_source_release);
        ret = idax_binding_ref(d, e, true);
        if (!ret) {
            ret = idax_get_pages(d, e->offset, e->length);
            if (ret) idax_binding_ref(d, e, false);
        }
        if (ret) { kfree(sources[i]); sources[i] = NULL; goto unlock_device; }
        end = e->logical + e->length;
    }
    mutex_unlock(&d->lock);
    handoff_elapsed(H_REGISTER_NS, work);
    if (a.reserved & IDAX_NATIVE_HANDOFF)
        lru_add_drain_all();
    inode_lock(file_inode(file));
    ret = filemap_write_and_wait(mapping);
    if (ret) goto unlock_inode;
    filemap_invalidate_lock(mapping);
    if (!(a.reserved & IDAX_NATIVE_HANDOFF)) {
        ret = invalidate_inode_pages2(mapping);
        if (ret) goto unlock_mapping;
        if (!mapping_empty(mapping)) { ret = -EBUSY; goto unlock_mapping; }
    }
    if (!mapping_idax_native(mapping)) {
        XA_STATE(xas, &mapping->i_pages, 0);
        void *value;
        /* Ordinary mappings may contain workingset shadow values. They must
         * leave before the native value interpretation becomes visible. */
        xas_set_update(&xas, workingset_update_node);
        spin_lock(&mapping->host->i_lock);
        xas_lock_irq(&xas);
        xas_for_each(&xas, value, ULONG_MAX)
            if (xa_is_value(value)) xas_store(&xas, NULL);
        set_bit(AS_IDAX_NATIVE, &mapping->flags);
        xas_unlock_irq(&xas);
        spin_unlock(&mapping->host->i_lock);
    }
    mapping_set_folio_order_range(mapping, 0, 0);
    a.installed = 0;
    for (i = 0; i < a.count; i++) {
        struct idax_extent *extent = &extents[i];
        struct native_source *source = sources[i];
        u64 pos;
        for (pos = 0; pos < extent->length; pos += PAGE_SIZE) {
            struct native_entry *e;
            pgoff_t index = (extent->logical + pos) >> PAGE_SHIFT;
            if (a.reserved & IDAX_NATIVE_HANDOFF) {
                void *old = xa_load(&mapping->i_pages, index);
                struct folio *folio;
                bool busy;
                if (profile) atomic64_inc(&handoff_stats[H_SCAN]);
                /* The invalidate lock excludes file faults and fills. Clean
                 * pinned folios remain ordinary cache; their references and
                 * accounting stay with Linux. Unchanged shared PTEs survive. */
                if (!old || xa_is_value(old)) {
                    if (old && profile) atomic64_inc(&handoff_stats[H_KEEP_SHARED]);
                    continue;
                }
                folio = filemap_get_folio(mapping, index);
                if (IS_ERR(folio)) continue;
                /* A write pin must keep the authoritative ordinary folio.
                 * Revoke file PTEs before testing references so fast GUP cannot
                 * acquire a new write pin after this check. Faults are excluded
                 * by the mapping invalidate lock. */
                if (folio_test_mlocked(folio) || folio_order(folio)) {
                    folio_put(folio);
                    if (profile) atomic64_inc(&handoff_stats[H_PINNED]);
                    continue;
                }
                work = stamp();
                if (mapping_mapped(mapping))
                    unmap_mapping_pages(mapping, index, 1, false);
                handoff_elapsed(H_UNMAP_NS, work);
                folio_lock(folio);
                busy = folio->mapping != mapping || folio_test_dirty(folio) ||
                    folio_test_writeback(folio) || folio_maybe_dma_pinned(folio) ||
                    folio_ref_count(folio) > 2 + folio_test_private(folio);
                folio_unlock(folio);
                folio_put(folio);
                if (busy) {
                    if (profile) atomic64_inc(&handoff_stats[H_PINNED]);
                    continue;
                }
                work = stamp();
                ret = invalidate_inode_pages2_range(mapping, index, index);
                handoff_elapsed(H_INVALIDATE_NS, work);
                if (ret == -EBUSY) {
                    if (profile) atomic64_inc(&handoff_stats[H_PINNED]);
                    ret = 0;
                    continue;
                }
                if (ret) break;
            }
            work = stamp();
            e = kzalloc(sizeof(*e), GFP_KERNEL);
            if (!e) { ret = -ENOMEM; break; }
            e->source = source;
            e->pfn = (d->physical + extent->offset + pos) >> PAGE_SHIFT;
            refcount_set(&e->refs, 1);
            refcount_inc(&source->refs);
            mutex_init(&e->lock);
            xa_lock_irq(&mapping->i_pages);
            ret = __xa_insert(&mapping->i_pages, index, entry_value(e), GFP_KERNEL);
            if (!ret) mapping->nr_shared++;
            xa_unlock_irq(&mapping->i_pages);
            if (ret) { entry_put(e); break; }
            a.installed++;
            handoff_elapsed(H_INSERT_NS, work);
        }
        if (ret) break;
    }
    /* Partially installed immutable entries remain valid on allocation error.
     * Repeating the operation first invalidates them, with balanced references. */
unlock_mapping:
    filemap_invalidate_unlock(mapping);
unlock_inode:
    inode_unlock(file_inode(file));
    if (!ret && copy_to_user(arg, &a, sizeof(a))) ret = -EFAULT;
    goto free_extents;
unlock_device:
    mutex_unlock(&d->lock);
free_extents:
    if (sources) {
        for (i = 0; i < a.count; i++)
            if (sources[i]) source_put(sources[i]);
        kfree(sources);
    }
    kvfree(extents);
put_file:
    fput(file);
    handoff_elapsed(H_TOTAL_NS, started);
    return ret;
}
