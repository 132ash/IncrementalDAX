// SPDX-License-Identifier: GPL-2.0
/* Optional guest side stream for cp. No workload pages, addresses or payloads.
 * Append only, so a fork can verify the exact prefix of its parent. */
#include <linux/kprobes.h>
#include <linux/module.h>
#include <linux/pagemap.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/vmalloc.h>

struct record {
	u64 offset, length;
	u32 inode, generation, removed, kind;
};
struct stream {
	char magic[8];
	u64 head;
	u8 reserved[PAGE_SIZE - 16];
	struct record rows[1U << 18];
};
struct probe {
	struct kretprobe rp;
	char kind;
};
struct operation {
	struct record row;
	struct address_space *mapping;
};
static struct stream *logbuf;
static DEFINE_RAW_SPINLOCK(lock);
static uint major_id, minor_id;
module_param(major_id, uint, 0400);
module_param(minor_id, uint, 0400);

static int enter(struct kretprobe_instance *ri, struct pt_regs *regs)
{
	struct operation *op = (void *)ri->data;
	char kind = container_of(get_kretprobe(ri), struct probe, rp)->kind;
	void *arg = (void *)regs_get_kernel_argument(regs, 0);
	unsigned long pos = regs_get_kernel_argument(regs, 1);
	struct inode *inode;

	if (strcmp(current->comm, "cp"))
		return 1;
	op->mapping = kind == 'S' ? ((struct file *)arg)->f_mapping : arg;
	inode = op->mapping->host;
	if (!inode || !S_ISREG(inode->i_mode) ||
	    inode->i_sb->s_dev != MKDEV(major_id, minor_id))
		return 1;
	/* S uses bytes. C and M use page indices and a page count. */
	op->row = (struct record){
		.offset = kind == 'S' ? *(loff_t *)pos : pos,
		.length = kind == 'M' ? regs_get_kernel_argument(regs, 2) - pos + 1 : 1,
		.inode = inode->i_ino,
		.generation = inode->i_generation,
		.removed = READ_ONCE(op->mapping->nr_shared),
		.kind = kind,
	};
	return 0;
}

static int leave(struct kretprobe_instance *ri, struct pt_regs *regs)
{
	struct operation *op = (void *)ri->data;
	long rc = regs_return_value(regs);
	unsigned long flags;
	u64 pos;

	if (op->row.kind == 'S') {
		if (rc <= 0)
			return 0;
		op->row.length = rc;
	} else if ((int)rc) {
		return 0;
	}
	/* A delta is corroborating evidence only. Confirm an actual cache
	 * insertion and stable frame independently from the ownership stream. */
	op->row.removed -= READ_ONCE(op->mapping->nr_shared);
	raw_spin_lock_irqsave(&lock, flags);
	pos = logbuf->head;
	if (pos < ARRAY_SIZE(logbuf->rows)) {
		logbuf->rows[pos] = op->row;
		smp_store_release(&logbuf->head, pos + 1);
	} else {
		WRITE_ONCE(logbuf->head, pos + 1);
	}
	raw_spin_unlock_irqrestore(&lock, flags);
	return 0;
}

#define PROBE(name, k) {{.kp.symbol_name = name, .entry_handler = enter, .handler = leave, \
	.data_size = sizeof(struct operation), .maxactive = 64}, k}
static struct probe probes[] = {
	PROBE("ext4_file_splice_read", 'S'),
	PROBE("idax_cache_materialize", 'M'),
	PROBE("idax_cache_cow", 'C'),
};

static int show(struct seq_file *file, void *v)
{
	unsigned long missed = READ_ONCE(logbuf->head) > ARRAY_SIZE(logbuf->rows);
	int i;

	for (i = 0; i < ARRAY_SIZE(probes); i++)
		missed += probes[i].rp.nmissed + probes[i].rp.kp.nmissed;
	seq_printf(file, "%lu\n", missed);
	for (i = 0; i < sizeof(*logbuf); i += PAGE_SIZE)
		seq_printf(file, "%lu\n", vmalloc_to_pfn((char *)logbuf + i));
	return 0;
}

static int __init start(void)
{
	int i, rc;

	if (!major_id)
		return -EINVAL;
	logbuf = vzalloc(sizeof(*logbuf));
	if (!logbuf)
		return -ENOMEM;
	memcpy(logbuf->magic, "CPTRACE1", 8);
	for (i = 0; i < ARRAY_SIZE(probes); i++) {
		rc = register_kretprobe(&probes[i].rp);
		if (rc)
			goto fail;
	}
	if (proc_create_single("idax_copy", 0400, NULL, show))
		return 0;
	rc = -ENOMEM;
fail:
	while (i--)
		unregister_kretprobe(&probes[i].rp);
	vfree(logbuf);
	return rc;
}

static void __exit stop(void)
{
	int i;

	remove_proc_entry("idax_copy", NULL);
	for (i = 0; i < ARRAY_SIZE(probes); i++)
		unregister_kretprobe(&probes[i].rp);
	vfree(logbuf);
}

module_init(start);
module_exit(stop);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Passive guest cp splice and IDAX cache observations");
