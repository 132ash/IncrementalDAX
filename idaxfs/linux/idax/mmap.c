// SPDX-License-Identifier: GPL-2.0-only
/* Optional view-lifetime observations of native file PTE transitions. */
#include <linux/module.h>
#include <linux/ktime.h>
#include <linux/uaccess.h>
#include "view.h"
#include "protocol.h"

struct mmap_record {
    struct hlist_node node;
    struct idax_mmap_page page;
    u64 pending_since;
};

static struct mmap_record *find_record(struct idax_view *v, u64 inode, u64 index)
{
    struct mmap_record *r;
    hash_for_each_possible(v->mmap_records, r, node, inode ^ index)
        if (r->page.inode == inode && r->page.file_page == index)
            return r;
    return NULL;
}

/* The caller owns the view through the DAX operation or control lock. */
static void prepare_record(struct idax_view *v, u64 inode, u64 index)
{
    struct mmap_record *r;
    bool exists;
    spin_lock(&v->mmap_stats_lock);
    exists = find_record(v, inode, index) != NULL;
    spin_unlock(&v->mmap_stats_lock);
    if (exists)
        return;
    r = kzalloc(sizeof(*r), GFP_NOFS);
    spin_lock(&v->mmap_stats_lock);
    if (!r) {
        v->mmap_stats.profile_dropped++;
    } else if (!find_record(v, inode, index)) {
        r->page.inode = inode;
        r->page.file_page = index;
        hash_add(v->mmap_records, &r->node, inode ^ index);
        r = NULL;
    }
    spin_unlock(&v->mmap_stats_lock);
    kfree(r);
}

void idax_mmap_destroy(struct idax_view *v)
{
    struct mmap_record *r;
    struct hlist_node *next;
    unsigned int bucket;
    hash_for_each_safe(v->mmap_records, bucket, next, r, node) {
        hash_del(&r->node);
        kfree(r);
    }
}

void idax_mmap_timing(struct idax_upper *u, u64 copy_ns, u64 state_ns)
{
    if (idax_mmap_profile && u && u->view) {
        spin_lock(&u->view->mmap_stats_lock);
        u->view->mmap_stats.input_copy_ns += copy_ns;
        u->view->mmap_stats.state_update_ns += state_ns;
        spin_unlock(&u->view->mmap_stats_lock);
    }
}

static void account_update(struct idax_view *v, struct address_space *mapping,
                           pgoff_t first, unsigned int count, struct page **pages,
                           const struct file_mapping_stats *stats, u64 started, u64 elapsed)
{
    unsigned int i;
    u64 inode = mapping->host->i_ino;
    for (i = 0; i < count; i++)
        if (pages[i])
            prepare_record(v, inode, first + i);
    spin_lock(&v->mmap_stats_lock);
    v->mmap_stats.pte_revoked += stats->removed;
    v->mmap_stats.pte_installed_write += stats->installed;
    v->mmap_stats.switch_pages_with_ptes += hweight64(stats->present_mask);
    v->mmap_stats.vma_visits += stats->vmas;
    v->mmap_stats.vma_scan_pages += stats->scan_pages;
    v->mmap_stats.unmap_ns += elapsed;
    v->mmap_stats.tlb_ns += stats->tlb_ns;
    for (i = 0; i < count; i++) {
        struct mmap_record *r;
        if (!pages[i])
            continue;
        v->mmap_stats.source_switch_pages++;
        r = find_record(v, inode, first + i);
        if (!r)
            continue;
        r->page.switch_generation = v->generation + 1;
        if (idax_lazy_mmap && stats->revoked[i]) {
            if (!r->page.pending_ptes) {
                r->pending_since = started;
                r->page.first_switch_generation = v->generation + 1;
                r->page.first_revisit_ns = 0;
            }
            r->page.pending_ptes += stats->revoked[i];
        }
    }
    spin_unlock(&v->mmap_stats_lock);
}

int idax_mmap_update(struct idax_upper *u, struct address_space *mapping,
                    pgoff_t first, unsigned int count, struct page **pages,
                    struct page **expected)
{
    struct file_mapping_stats stats = { .first = first };
    bool profile = idax_mmap_profile && u->view;
    u64 started = profile ? ktime_get_ns() : 0;
    unsigned int i = 0;
    int ret = 0;

    if (!count || count > ARRAY_SIZE(stats.revoked))
        return -E2BIG;
    if (idax_lazy_mmap) {
        while (i < count) {
            unsigned int begin;
            while (i < count && !pages[i])
                i++;
            begin = i;
            while (i < count && pages[i])
                i++;
            if (i > begin && mapping_mapped(mapping))
                mapping_unmap_file_pages(mapping, first + begin, i - begin,
                                         profile ? &stats : NULL);
        }
    } else if (mapping_mapped(mapping)) {
        ret = mapping_replace_file_pages_profiled(mapping, first, count, pages,
                                                   expected, profile ? &stats : NULL);
    }
    if (profile)
        account_update(u->view, mapping, first, count, pages, &stats,
                       started, ktime_get_ns() - started);
    return ret;
}

int idax_mmap_update_dax(struct dax_device *dax, struct address_space *mapping,
                         pgoff_t first, unsigned int count, struct page **pages)
{
    struct idax_view *v = dax_get_private(dax);
    return idax_mmap_update(v->upper, mapping, first, count, pages, NULL);
}

bool idax_mmap_profiling(struct dax_device *dax)
{
    return idax_mmap_profile;
}

void idax_mmap_event(struct dax_device *dax, const struct dax_mmap_event *e)
{
    struct idax_view *v = dax_get_private(dax);
    struct mmap_record *r;
    const struct idax_extent *source;
    u64 source_generation, layer = 0;
    u64 inode, now;
    if (!idax_mmap_profile)
        return;
    if (!e->mapping) {
        spin_lock(&v->mmap_stats_lock);
        v->mmap_stats.input_copy_ns += e->copy_ns;
        spin_unlock(&v->mmap_stats_lock);
        return;
    }
    source_generation = v->generation + 1;
    inode = e->mapping->host->i_ino;
    if (e->private_page) {
        if (v->upper && v->upper->pool_dev)
            layer = idax_binding_read(v->dev, v->upper->pool_binding, IDAX_LAYER);
    } else if ((source = idax_lookup(v, e->logical)) && source->binding != U64_MAX) {
        const struct idax_binding_usage *b = &v->bindings[source->binding];
        source_generation = b->source_generation;
        layer = b->layer;
    } else {
        source_generation = 0;
    }
    prepare_record(v, inode, e->index);
    now = ktime_get_ns();
    spin_lock(&v->mmap_stats_lock);
    v->mmap_stats.faults += e->fault;
    v->mmap_stats.source_lookup_ns += e->lookup_ns;
    v->mmap_stats.pte_install_ns += e->install_ns;
    v->mmap_stats.pte_installed_fault += e->installed;
    r = find_record(v, inode, e->index);
    if (r) {
        r->page.logical = e->logical;
        r->page.source_generation = source_generation;
        r->page.source_layer = layer;
        r->page.source_private = e->private_page;
        r->page.faults += e->fault;
        r->page.installs += e->installed;
        if (r->page.pending_ptes) {
            v->mmap_stats.lazy_faults += e->fault;
            if (e->installed && !r->page.first_revisit_ns) {
                u64 delay = now - r->pending_since;
                r->page.first_revisit_ns = delay;
                v->mmap_stats.first_revisits++;
                v->mmap_stats.first_revisit_ns += delay;
                v->mmap_stats.first_revisit_max_ns =
                    max(v->mmap_stats.first_revisit_max_ns, delay);
            }
            r->page.pending_ptes -= min_t(u64, r->page.pending_ptes, e->installed);
        }
    }
    spin_unlock(&v->mmap_stats_lock);
}

int idax_mmap_ioctl(struct idax_device *d, unsigned int cmd, void __user *arg)
{
    struct idax_view *v;
    u32 id, flags = idax_lazy_mmap | (idax_mmap_profile << 1);
    if (get_user(id, (u32 __user *)arg))
        return -EFAULT;
    if (id >= IDAX_MAX_VIEWS || !(v = d->views[id]))
        return -ENOENT;
    if (cmd == IDAX_MMAP_STATS) {
        struct idax_mmap_stats stats;
        spin_lock(&v->mmap_stats_lock);
        stats = v->mmap_stats;
        spin_unlock(&v->mmap_stats_lock);
        stats.id = id;
        stats.flags = flags;
        return copy_to_user(arg, &stats, sizeof(stats)) ? -EFAULT : 0;
    } else {
        struct idax_mmap_page page;
        struct mmap_record *r;
        if (copy_from_user(&page, arg, sizeof(page)))
            return -EFAULT;
        spin_lock(&v->mmap_stats_lock);
        r = find_record(v, page.inode, page.file_page);
        if (r)
            page = r->page;
        spin_unlock(&v->mmap_stats_lock);
        if (!r)
            return -ENOENT;
        page.id = id;
        page.flags = flags;
        return copy_to_user(arg, &page, sizeof(page)) ? -EFAULT : 0;
    }
}
