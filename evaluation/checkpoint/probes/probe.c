// SPDX-License-Identifier: GPL-2.0
/* Guest-only observation module for diagnostic replays. The host reads the ring.
 * Never create file mappings, pin workload pages, or change a return value. */
#include <linux/kprobes.h>
#include <linux/module.h>
#include <linux/pagemap.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/tracepoint.h>
#include <linux/vmalloc.h>

#ifdef IDAX_LARGE_RING
/* Full handoff can evict more than 2^18 folios between freeze and restore. */
#define COUNT (1U << 19)
#else
#define COUNT (1U << 18)
#endif
struct record {
	u64 offset, length;
	u32 inode, generation;
	u32 extra, kind;
};
struct stream {
	char magic[8];
	u64 head;
	u8 reserved[PAGE_SIZE-16];
	struct record rows[COUNT];
};
static struct stream *ring;
static DEFINE_RAW_SPINLOCK(lock);
static uint major_id, minor_id;
module_param(major_id, uint, 0400);
module_param(minor_id, uint, 0400);

static bool relevant(struct inode *inode)
{
	return inode && S_ISREG(inode->i_mode) &&
		inode->i_sb->s_dev == MKDEV(major_id, minor_id);
}

static void append(struct record r)
{
	unsigned long flags;
	u64 pos;

	raw_spin_lock_irqsave(&lock, flags);
	pos = ring->head;
	ring->rows[pos % COUNT] = r;
	smp_store_release(&ring->head, pos + 1);
	raw_spin_unlock_irqrestore(&lock, flags);
}

#ifdef IDAX_WRITERS
/* Private metadata only. Publish both rows under one cursor, even on wrap.
 * A basename suffix is a hint about the write target, never a file identity. */
static void append_write(struct record row, struct file *file)
{
	struct dentry *d = file->f_path.dentry;
	struct {
		char comm[TASK_COMM_LEN];
		u32 tgid;
		char suffix[8];
		u32 kind;
	} who = { .tgid = current->tgid, .kind = '@' };
	unsigned long flags;
	u64 pos;

	BUILD_BUG_ON(sizeof(who) != sizeof(row));
	get_task_comm(who.comm, current->group_leader);
	if (spin_trylock(&d->d_lock)) {
		unsigned int len = d->d_name.len;
		size_t n = min_t(size_t, len, sizeof(who.suffix));

		memcpy(who.suffix, d->d_name.name + len - n, n);
		spin_unlock(&d->d_lock);
	}
	raw_spin_lock_irqsave(&lock, flags);
	pos = ring->head;
	memcpy(&ring->rows[pos % COUNT], &who, sizeof(who));
	ring->rows[(pos + 1) % COUNT] = row;
	smp_store_release(&ring->head, pos + 2);
	raw_spin_unlock_irqrestore(&lock, flags);
}
#endif

static struct record event(struct inode *inode, char kind, u64 off, u64 len, u32 extra)
{
	return (struct record) {off, len, inode->i_ino, inode->i_generation, extra, kind};
}

#ifdef IDAX_OWNERSHIP
#include "ownership.h"
#ifdef IDAX_BRANCHES
#include "branches.h"
#endif
#include "writeback.h"
#endif

static void cache(void *tag, struct folio *f)
{
	struct inode *inode = f->mapping->host;
	if (relevant(inode))
		append(event(inode, (unsigned long)tag, f->index, folio_nr_pages(f), folio_pfn(f)));
}

static void truncate_file(void *tag, struct inode *inode)
{
	if (relevant(inode))
		append(event(inode, (unsigned long)tag, i_size_read(inode), 0, 0));
}

static void new_inode_event(void *tag, struct inode *inode, struct inode *dir, int mode)
{
	truncate_file((void *)'N', inode);
}

static void dax(void *tag, unsigned int kind, u64 binding, u64 generation, u64 off, u64 len)
{
	append((struct record) {off, len, binding, generation, kind, 'D'});
}

static struct {
	const char *name;
	void *func, *tag;
	struct tracepoint *point;
} hooks[] = {
	{"mm_filemap_add_to_page_cache", cache, (void *)'+'},
	{"mm_filemap_delete_from_page_cache", cache, (void *)'-'},
	{"ext4_truncate_enter", truncate_file, (void *)'T'},
	{"ext4_free_inode", truncate_file, (void *)'X'},
	{"ext4_allocate_inode", new_inode_event},
	{"idax_native_access", dax},
#ifdef IDAX_OWNERSHIP
	{"ext4_ext_map_blocks_exit", extent_result},
	{"block_rq_issue", root_issue},
	{"block_rq_complete", root_complete},
	{"block_rq_requeue", root_requeue},
#endif
};

static void find_hook(struct tracepoint *tp, void *data)
{
	int i;
	for (i = 0; i < ARRAY_SIZE(hooks); i++)
		if (!strcmp(tp->name, hooks[i].name))
			hooks[i].point = tp;
}

struct operation {
	struct record row;
	struct kiocb *iocb;
#ifdef IDAX_BRANCHES
	struct fingerprint fp;
#endif
};
struct probe {
	struct kretprobe rp;
	char kind;
};

static int enter(struct kretprobe_instance *ri, struct pt_regs *regs)
{
	struct operation *op = (void *)ri->data;
	char kind = container_of(get_kretprobe(ri), struct probe, rp)->kind;
	void *arg = (void *)regs_get_kernel_argument(regs, 0);
	struct inode *inode;
	struct vm_area_desc *desc;
	struct vm_fault *vmf;
	struct dentry *dentry;

	switch (kind) {
#ifdef IDAX_OWNERSHIP
	case 'w': {
		struct address_space *m = (void *)regs_get_kernel_argument(regs, 1);
		struct folio *folio = (void *)regs_get_kernel_argument(regs, 5);
		if (!relevant(m->host))
			return 1;
		remember_file(m->host);
		/* Snapshot scalar identity under the lock. Only count a positive
		 * write_end result, never dereference the folio at return. */
		op->row = event(m->host, kind, regs_get_kernel_argument(regs, 2),
				0, folio_pfn(folio));
#ifdef IDAX_BRANCHES
		write_fingerprint(&op->fp, m, folio, op->row.offset,
				  regs_get_kernel_argument(regs, 4));
#endif
		return 0;
	}
	case 'V':
		if (relevant(arg))
			append(event(arg, kind, 0, 0, 0));
		return 1;
	case 'b':
		observe_submit(arg, (void *)regs_get_kernel_argument(regs, 1),
			       regs_get_kernel_argument(regs, 2));
		return 1;
	case 'S':
	case 'Z': {
		struct super_block *sb = arg;
		if (sb->s_dev != MKDEV(major_id, minor_id) ||
		    strcmp(sb->s_type->name, "ext4"))
			return 1;
		op->row = marker(sb, kind);
		if (kind == 'Z')
			return 0;
		append(op->row);
		census(sb);
		append(marker(sb, 'E'));
		return 1;
	}
#endif
	case 'R':
	case 'W':
		op->iocb = arg;
		inode = file_inode(op->iocb->ki_filp);
		if (!relevant(inode))
			return 1;
		op->row = event(inode, kind, 0, 0, op->iocb->ki_flags & IOCB_DIRECT);
		break;
	case 'A':
		desc = arg;
		inode = file_inode(desc->file);
		if (!relevant(inode))
			return 1;
		op->row = event(inode, kind, desc->pgoff, desc->end - desc->start,
			desc->vm_flags & (VM_SHARED | VM_WRITE));
		break;
	case 'F':
	case 'P':
		vmf = arg;
		inode = file_inode(vmf->vma->vm_file);
		if (!relevant(inode))
			return 1;
		op->row = event(inode, kind, vmf->pgoff, 1, 0);
		break;
	case 'H':
		inode = file_inode((struct file *)arg);
		if (relevant(inode))
			append(event(inode, kind, 0, 0, 0));
		return 1;
	case 'L':
		dentry = (void *)regs_get_kernel_argument(regs, 2);
		inode = d_inode(dentry);
		if (!relevant(inode))
			return 1;
		dentry = (void *)regs_get_kernel_argument(regs, 4);
		op->row = event(inode, kind, 0, 0, d_inode(dentry) != NULL);
		break;
	case 'U': {
		struct address_space *m = arg;
		struct folio *f = (void *)regs_get_kernel_argument(regs, 2);
		if (m && relevant(m->host))
			append(event(m->host, kind, f->index, folio_nr_pages(f), 0));
		return 1;
	}
	default:
		return 1;
	}
	return 0;
}

static int leave(struct kretprobe_instance *ri, struct pt_regs *regs)
{
	struct operation *op = (void *)ri->data;
	long rc = regs_return_value(regs);

	if (op->row.kind == 'w') {
		if ((int)rc <= 0)
			return 0;
		op->row.length = (int)rc;
#ifdef IDAX_BRANCHES
		if (op->fp.copied != (int)rc)
			op->fp.valid = 0;
		append_fingerprint(&op->fp, op->row);
		return 0;
#endif
	} else if (op->row.kind == 'R' || op->row.kind == 'W') {
		if (rc <= 0)
			return 0;
		op->row.offset = op->iocb->ki_pos - rc; /* includes append and short writes */
		op->row.length = rc;
#ifdef IDAX_WRITERS
		if (op->row.kind == 'W') {
			append_write(op->row, op->iocb->ki_filp);
			return 0;
		}
#endif
	} else if (op->row.kind == 'F' || op->row.kind == 'P') {
		if (rc & (VM_FAULT_RETRY | VM_FAULT_ERROR))
			return 0;
		if (op->row.kind == 'F' && !(rc & VM_FAULT_LOCKED))
			return 0;
	} else if (rc) {
		return 0;
	}
	append(op->row);
	return 0;
}

#define PROBE(name, k) {{.kp.symbol_name = name, .entry_handler = enter, .handler = leave, \
	.data_size = sizeof(struct operation), .maxactive = 256}, k}
static struct probe probes[] = {
	PROBE("ext4_file_read_iter", 'R'), PROBE("ext4_file_write_iter", 'W'),
	PROBE("filemap_fault", 'F'),
	PROBE("ext4_file_mmap_prepare", 'A'), PROBE("ext4_page_mkwrite", 'P'),
	PROBE("idax_cache_mkwrite", 'P'), PROBE("ext4_fallocate", 'H'),
	PROBE("ext4_rename2", 'L'), PROBE("__folio_migrate_mapping", 'U'),
#ifdef IDAX_OWNERSHIP
	PROBE("idax_cache_write_end", 'w'), PROBE("handoff_invalidate", 'V'),
	PROBE("ext4_bio_write_folio", 'b'), PROBE("idax_handoff_presync", 'S'),
	PROBE("freeze_super", 'Z'), PROBE("freeze_super_memory", 'Z'),
#endif
};

static int show(struct seq_file *file, void *v)
{
	int i;
	unsigned long missed = 0;
	for (i = 0; i < ARRAY_SIZE(probes); i++)
		missed += probes[i].rp.nmissed + probes[i].rp.kp.nmissed;
	seq_printf(file, "%lu\n", missed);
	if (!missed)
		for (i = 0; i < sizeof(*ring); i += PAGE_SIZE)
			seq_printf(file, "%lu\n", vmalloc_to_pfn((char *)ring + i));
	return 0;
}

static int __init start(void)
{
	int i, j = 0, rc;
	if (!major_id)
		return -EINVAL;
	ring = vzalloc(sizeof(*ring));
	if (!ring)
		return -ENOMEM;
	memcpy(ring->magic, "IDAXLOG1", 8);
	for_each_kernel_tracepoint(find_hook, NULL);
	for (i = 0; i < ARRAY_SIZE(hooks); i++) {
		rc = hooks[i].point ?
			tracepoint_probe_register(hooks[i].point, hooks[i].func, hooks[i].tag) : -ENOENT;
		if (rc)
			goto fail;
	}
	for (j = 0; j < ARRAY_SIZE(probes); j++) {
		rc = register_kretprobe(&probes[j].rp);
		if (rc)
			goto fail;
	}
	if (proc_create_single("idax_observe", 0400, NULL, show))
		return 0;
	rc = -ENOMEM;
fail:
	pr_err("idax_observe init at hook %d probe %d failed %d\n", i, j, rc);
	while (j--)
		unregister_kretprobe(&probes[j].rp);
	while (i--)
		tracepoint_probe_unregister(hooks[i].point, hooks[i].func, hooks[i].tag);
	tracepoint_synchronize_unregister();
	vfree(ring);
	return rc;
}

static void __exit stop(void)
{
	int i;
	remove_proc_entry("idax_observe", NULL);
	for (i = 0; i < ARRAY_SIZE(probes); i++)
		unregister_kretprobe(&probes[i].rp);
	for (i = 0; i < ARRAY_SIZE(hooks); i++)
		tracepoint_probe_unregister(hooks[i].point, hooks[i].func, hooks[i].tag);
	tracepoint_synchronize_unregister();
	vfree(ring);
}

module_init(start);
module_exit(stop);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Diagnostic ext4 demand and filemap lifetime stream");
