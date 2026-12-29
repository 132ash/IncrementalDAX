// SPDX-License-Identifier: GPL-2.0-only
/*
 * Test guest only. checkpoint_flush is issued once with the disk frozen,
 * sealed and acknowledged. Never invalidate the IDAX XArray values (including
 * base pages) or issue a new sync. All state is serialized by page_reporting_mutex.
 */
#include <linux/fs/super.h>
#include <linux/pagemap.h>
#include <linux/pagevec.h>
#include <linux/swap.h>

bool idax_clear_enabled;
struct clear_result {
	u64 attempted, cleared, resident, scan_ns, confirm_ns;
};

/* Expose one row per save along this VM's ancestry. Even 24 maximal u64
 * rows fit in one sysfs page. A truncated receipt is never acceptable. */
static struct clear_result clear_history[24];
static unsigned int clear_depth;
static struct clear_result clearing;

int idax_clear_counts_get(char *buf, const struct kernel_param *kp);
int idax_clear_counts_get(char *buf, const struct kernel_param *kp)
{
	struct clear_result *r;
	unsigned int i;
	int n;

	mutex_lock(&page_reporting_mutex);
	n = sysfs_emit(buf, "%u\n", clear_depth);
	for (i = 0; i < clear_depth; ++i) {
		r = &clear_history[i];
		n += sysfs_emit_at(buf, n, "%llu %llu %llu %llu %llu %llu\n",
				   r->attempted, r->cleared, r->attempted - r->cleared,
				   r->resident, r->scan_ns, r->confirm_ns);
	}
	mutex_unlock(&page_reporting_mutex);
	return n;
}

/* Retain coordinates only, coalescing adjacent successes. Pins on the
 * filesystem and inode outlive iterate_supers() but never the checkpoint. */
struct clear_range {
	struct list_head list;
	struct inode *inode;
	pgoff_t start, end;
};
static LIST_HEAD(clear_ranges);

static void clear_folio(struct inode *inode, struct folio *folio)
{
	struct clear_range *last, *new = NULL;
	pgoff_t start = folio->index;
	unsigned long n;

	if (folio->mapping != inode->i_mapping || folio_test_dirty(folio) ||
	    folio_test_writeback(folio) || folio_test_unevictable(folio) ||
	    folio_mapped(folio) || folio_maybe_dma_pinned(folio))
		return;
	last = list_first_entry_or_null(&clear_ranges, struct clear_range, list);
	if (!last || last->inode != inode || start != last->end) {
		new = kmalloc(sizeof(*new), GFP_NOWAIT | __GFP_NOWARN);
		if (!new)
			return; /* Can't confirm this range, count it as skipped. */
	}
	/* Same non-forcing, refcount-checked primitive as drop_caches. */
	n = mapping_evict_folio(inode->i_mapping, folio);
	if (!n) {
		kfree(new);
		return;
	}
	if (new) {
		ihold(inode);
		atomic_inc(&inode->i_sb->s_active);
		new->inode = inode;
		new->start = start;
		list_add(&new->list, &clear_ranges);
		last = new;
	}
	last->end = start + n;
	clearing.cleared += n;
}

static void clear_sb(struct super_block *sb, void *unused)
{
	struct inode *inode, *prev = NULL;

	/* The guest has block-backed regular files on the root and tools
	 * disks. tmpfs, anonymous and pseudo filesystems are not disk cache. */
	if (!sb->s_bdev)
		return;
	spin_lock(&sb->s_inode_list_lock);
	list_for_each_entry(inode, &sb->s_inodes, i_sb_list) {
		struct folio_batch batch;
		pgoff_t pos = 0;
		unsigned int i;

		spin_lock(&inode->i_lock);
		if ((inode_state_read(inode) & (I_FREEING | I_WILL_FREE | I_NEW)) ||
		    !S_ISREG(inode->i_mode) || !inode->i_mapping->nrpages) {
			spin_unlock(&inode->i_lock);
			continue;
		}
		__iget(inode);
		spin_unlock(&inode->i_lock);
		spin_unlock(&sb->s_inode_list_lock);

		folio_batch_init(&batch);
		/* filemap_get_folios skips DAX entries and shadows. Include
		 * locked and writeback folios in attempted, but never wait. */
		while (filemap_get_folios(inode->i_mapping, &pos, -1, &batch)) {
			for (i = 0; i < folio_batch_count(&batch); ++i) {
				struct folio *f = batch.folios[i];

				clearing.attempted += folio_nr_pages(f);
				if (folio_trylock(f)) {
					clear_folio(inode, f);
					folio_unlock(f);
				}
			}
			folio_batch_release(&batch);
			cond_resched();
		}
		iput(prev);
		prev = inode;
		cond_resched();
		spin_lock(&sb->s_inode_list_lock);
	}
	spin_unlock(&sb->s_inode_list_lock);
	iput(prev);
}

/* Diagnostic kretprobe brackets only the actual clear in the clearing task. */
static noinline __noclone void idax_clear_cache(void)
{
	u64 start = ktime_get_ns();

	memset(&clearing, 0, sizeof(clearing));
	lru_add_drain_all();
	iterate_supers(clear_sb, NULL);
	clearing.scan_ns = ktime_get_ns() - start;
}

static void confirm_clear(void)
{
	struct clear_range *r, *tmp;
	u64 start = ktime_get_ns();

	/* Observe at the end of the regular reporting pass. No lookup
	 * instantiates a missing page or treats a shadow as ordinary RAM. */
	list_for_each_entry_safe(r, tmp, &clear_ranges, list) {
		struct super_block *sb = r->inode->i_sb;
		struct xarray *pages = &r->inode->i_mapping->i_pages;
		pgoff_t i;

		for (i = r->start; i < r->end; i++) {
			void *entry = xa_load(pages, i);

			if (entry && !xa_is_value(entry))
				clearing.resident++;
			cond_resched();
		}
		iput(r->inode);
		deactivate_super(sb);
		list_del(&r->list);
		kfree(r);
	}
	clearing.confirm_ns = ktime_get_ns() - start;
	clear_history[clear_depth++] = clearing;
}
