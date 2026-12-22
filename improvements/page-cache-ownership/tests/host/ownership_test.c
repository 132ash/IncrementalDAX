// SPDX-License-Identifier: GPL-2.0
/* Disposable, single-workload L1 only. A fresh open owns one version.
 * There is no replacement or reactivation and no address is exported.
 */
#include <linux/anon_inodes.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/pagevec.h>
#include <linux/slab.h>
#include "protocol.h"

struct trial {
	struct mutex lock;
	struct page *page;
	bool pinned, retired;
	atomic_t views;
	unsigned int rejected;
};

static bool original(struct page *page)
{
	return !folio_test_large(page_folio(page)) && PageAnonNotKsm(page) &&
		!page_has_type(page) && !memchr_inv(page_address(page), ORIGINAL, PAGE_SIZE);
}

/* The writer is the sole thread driving a stopped vCPU. A temporary
 * ordinary reference spans the transition to the diagnostic pin.
 */
static int hold(struct trial *t, unsigned long addr)
{
	struct vm_area_struct *vma = vma_lookup(current->mm, addr);
	struct folio_batch temporary;
	struct page *before, *pin;
	int refs, rc = -EBUSY;

	if (!PAGE_ALIGNED(addr) || !vma || !vma_is_anonymous(vma) ||
	    !(vma->vm_flags & VM_WRITE) || (vma->vm_flags & (VM_SHARED | VM_LOCKED)))
		return -EINVAL;
	if (get_user_pages(addr, 1, 0, &before) != 1)
		return -EFAULT;
	refs = page_count(before);
	if (!original(before) || folio_mapcount(page_folio(before)) != 1 ||
	    folio_maybe_dma_pinned(page_folio(before)) ||
	    pin_user_pages(addr, 1, 0, &pin) != 1)
		goto out;
	if (pin != before || page_count(pin) != refs + GUP_PIN_COUNTING_BIAS) {
		unpin_user_page(pin);
		goto out;
	}
	t->page = pin;
	t->pinned = true;
	pr_info("IDAX_PIN ordinary_refs_including_get=%d pinned_including_get=%d same=1 lru=%d\n",
		refs, page_count(pin), folio_test_lru(page_folio(pin)));
	/* Release our temporary GET via the documented folio batch helper.
	 * This also processes deferred local LRU additions (mm/swap.c).
	 * Never discount a residual reference in detached().
	 */
	folio_batch_init(&temporary);
	folio_batch_add(&temporary, page_folio(before));
	folio_batch_release(&temporary);
	pr_info("IDAX_HELD refs=%d lru=%d\n", page_count(pin), folio_test_lru(page_folio(pin)));
	return 0;
out:
	put_page(before);
	return rc;
}

/* After memslot deletion and munmap, refuse any unexplained reference.
 * The expected count is the order-0 FOLL_PIN bias.
 */
static bool detached(struct trial *t)
{
	if (!t->page)
		return false;
	if (!t->pinned)
		return true;
	return original(t->page) && !folio_mapped(page_folio(t->page)) &&
		page_count(t->page) == GUP_PIN_COUNTING_BIAS;
}

static int view_mmap(struct file *view, struct vm_area_struct *vma)
{
	struct file *owner = view->private_data;
	struct trial *t = owner->private_data;
	int rc;

	if (vma->vm_pgoff || vma->vm_end - vma->vm_start != PAGE_SIZE)
		return -ERANGE;
	if (!(vma->vm_flags & VM_MAYSHARE) || !(vma->vm_flags & VM_READ) ||
	    vma->vm_flags & (VM_WRITE | VM_EXEC))
		return -EACCES;
	vm_flags_clear(vma, VM_MAYWRITE | VM_MAYEXEC);
	vm_flags_set(vma, VM_DONTDUMP | VM_DONTEXPAND | VM_DONTCOPY);
	mutex_lock(&t->lock);
	if (t->retired)
		rc = -ESTALE;
	else if (!detached(t))
		rc = -EBUSY;
	else {
		rc = vm_insert_page(vma, vma->vm_start, t->page);
		if (t->pinned && rc == -EINVAL)
			t->rejected++;
	}
	mutex_unlock(&t->lock);
	return rc;
}

static int view_close(struct inode *inode, struct file *view)
{
	struct file *owner = view->private_data;
	struct trial *t = owner->private_data;

	atomic_dec(&t->views);
	fput(owner);
	return 0;
}

static const struct file_operations view_ops = {
	.owner = THIS_MODULE, .mmap = view_mmap, .release = view_close,
};

static void drop(struct trial *t)
{
	if (t->pinned)
		unpin_user_page(t->page);
	else
		put_page(t->page);
	t->page = NULL;
}

static long command(struct file *file, unsigned int cmd, unsigned long arg)
{
	struct trial *t = file->private_data;
	int rc = -EBUSY;

	if (cmd == HOLD_ANON)
		mmap_read_lock(current->mm);
	mutex_lock(&t->lock);
	switch (cmd) {
	case HOLD_ANON:
		if (!t->retired && !t->page)
			rc = hold(t, arg);
		break;
	case MAKE_CONTROL:
		if (!t->retired && !t->page) {
			t->page = alloc_page(GFP_KERNEL | __GFP_ZERO);
			if (t->page)
				memset(page_address(t->page), CONTROL, PAGE_SIZE);
			rc = t->page ? 0 : -ENOMEM;
		}
		break;
	case CHECK_HELD:
		if (t->page && t->pinned)
			pr_info("IDAX_CHECK original=%d maps=%d refs=%d\n", original(t->page),
				folio_mapcount(page_folio(t->page)), page_count(t->page));
		if (detached(t))
			rc = page_count(t->page);
		break;
	case GET_VIEW:
		if (arg != TRIAL_VERSION || t->retired) {
			rc = -ESTALE;
			break;
		}
		if (!detached(t))
			break;
		atomic_inc(&t->views);
		rc = anon_inode_getfd("[idax-test-ro]", &view_ops, get_file(file),
				      O_RDONLY | O_CLOEXEC);
		if (rc < 0) {
			atomic_dec(&t->views);
			fput(file);
		}
		break;
	case REJECTIONS:
		rc = t->rejected;
		break;
	case RETIRE_VIEW:
		t->retired = true; /* deny new mappings, drain existing views */
		rc = 0;
		break;
	case DROP_HELD:
		if (t->retired && !atomic_read(&t->views) && detached(t)) {
			drop(t);
			rc = 0;
		}
		break;
	default:
		rc = -ENOTTY;
	}
	mutex_unlock(&t->lock);
	if (cmd == HOLD_ANON)
		mmap_read_unlock(current->mm);
	return rc;
}

static int trial_open(struct inode *inode, struct file *file)
{
	struct trial *t = kzalloc(sizeof(*t), GFP_KERNEL);

	if (!t)
		return -ENOMEM;
	mutex_init(&t->lock);
	file->private_data = t;
	return 0;
}

static int trial_close(struct inode *inode, struct file *file)
{
	struct trial *t = file->private_data;

	if (t->page)
		drop(t);
	kfree(t);
	return 0;
}

static const struct file_operations operations = {
	.owner = THIS_MODULE, .open = trial_open, .release = trial_close,
	.unlocked_ioctl = command,
};

static struct miscdevice trial_device = {
	.minor = MISC_DYNAMIC_MINOR, .name = "idax_trial", .mode = 0600,
	.fops = &operations,
};
module_misc_device(trial_device);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Nested IDAX one-page read-only mapping diagnostic");
