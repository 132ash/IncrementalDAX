// SPDX-License-Identifier: GPL-2.0-only
/* Small-graph diagnostics only. Observe the writer's first freeze, including
 * all write requests made by sync_filesystem. Do not keep folios alive. */
#include <linux/blk-mq.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/kprobes.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mount.h>
#include <linux/pagemap.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/tracepoint.h>

enum { DATA = 41, TARGETS = DATA + 2, PER_PAGE = PAGE_SIZE / 512 };
static int data_fd = -1, warm_fd = -1;
static unsigned int count;
static unsigned long long sectors[TARGETS];
module_param(data_fd, int, 0400);
module_param(warm_fd, int, 0400);
module_param_array(sectors, ullong, &count, 0400);

struct observed {
    atomic64_t read, before, during, completed, errors;
    int dirty, wb, mapped, pinned;
    s64 gpa;
};

static struct inode *files[2];
static struct vfsmount *mounts[2];
static struct observed pages[TARGETS];
static struct tracepoint *tp_issue, *tp_complete;
enum { WRITING, FREEZING, DONE };
static atomic_t phase = ATOMIC_INIT(WRITING);
static int sampled;

static void account(struct request *rq, unsigned int bytes, bool ending, blk_status_t error)
{
    struct super_block *sb = files[0]->i_sb;
    sector_t first, last;
    int i, state;

    if (!rq->q->disk || disk_devt(rq->q->disk) != sb->s_dev)
        return;
    state = atomic_read(&phase);
    if (state == DONE)
        return;
    if (state == FREEZING && READ_ONCE(sb->s_writers.frozen) == SB_UNFROZEN) {
        atomic_set(&phase, DONE);
        return;
    }

    if (error && !bytes)
        bytes = blk_rq_bytes(rq);
    if (!bytes)
        return;
    first = blk_rq_pos(rq);
    last = first + DIV_ROUND_UP((u64)bytes, 512);
    for (i = 0; i < TARGETS; ++i) {
        struct observed *p = &pages[i];
        sector_t begin = sectors[i], end = begin + PER_PAGE;
        sector_t nr;

        if (first >= end || last <= begin)
            continue;
        nr = min(last, end) - max(first, begin);
        if (error || (bytes & 511) || (req_op(rq) != REQ_OP_WRITE && req_op(rq) != REQ_OP_READ))
            atomic64_inc(&p->errors);
        else if (ending) {
            if (req_op(rq) == REQ_OP_WRITE)
                atomic64_add(nr, &p->completed);
        } else if (req_op(rq) == REQ_OP_READ)
            atomic64_add(nr, &p->read);
        else
            atomic64_add(nr, state == WRITING ? &p->before : &p->during);
    }
}

static void on_issue(void *unused, struct request *rq)
{
    account(rq, blk_rq_bytes(rq), false, BLK_STS_OK);
}

static void on_complete(void *unused, struct request *rq, blk_status_t error, unsigned int bytes)
{
    account(rq, bytes, true, error);
}

static void find_points(struct tracepoint *tp, void *unused)
{
    if (!strcmp(tp->name, "block_rq_issue"))
        tp_issue = tp;
    else if (!strcmp(tp->name, "block_rq_complete"))
        tp_complete = tp;
}

static void sample_folio(int i)
{
    struct address_space *mapping = files[i >= DATA]->i_mapping;
    pgoff_t index = i < DATA ? i * 2017 % 4096 : i - DATA;
    struct observed *p = &pages[i];
    struct folio *folio;

    /* A non-blocking sample. Revalidate after speculative get and locking.
     * An exceptional value, missing entry, lock conflict or race stays -1. */
    rcu_read_lock();
    folio = xa_load(&mapping->i_pages, index);
    if (!folio || xa_is_value(folio) || !folio_try_get(folio)) {
        rcu_read_unlock();
        return;
    }
    if (folio != xa_load(&mapping->i_pages, index)) {
        rcu_read_unlock();
        goto put;
    }
    rcu_read_unlock();
    if (!folio_trylock(folio))
        goto put;
    if (folio->mapping == mapping && folio->index == index && !folio_test_large(folio)) {
        p->dirty = folio_test_dirty(folio);
        p->wb = folio_test_writeback(folio);
        p->mapped = folio_mapped(folio);
        p->pinned = folio_maybe_dma_pinned(folio);
        p->gpa = (s64)folio_pfn(folio) << PAGE_SHIFT;
    }
    folio_unlock(folio);
put:
    folio_put(folio);
}

static int on_sync(struct kprobe *kp, struct pt_regs *regs)
{
    struct super_block *sb = (void *)regs_get_kernel_argument(regs, 0);
    int i;

    if (sb != files[0]->i_sb || READ_ONCE(sb->s_writers.frozen) != SB_FREEZE_PAGEFAULT)
        return 0;
    if (atomic_cmpxchg(&phase, WRITING, FREEZING) != WRITING) {
        atomic_set(&phase, DONE);
        return 0;
    }
    for (i = 0; i < TARGETS; ++i)
        sample_folio(i);
    smp_store_release(&sampled, 1);
    return 0;
}

static struct kprobe sync_probe = {
    .symbol_name = "sync_filesystem",
    .pre_handler = on_sync,
};

static int show(struct seq_file *out, void *unused)
{
    int i, ready = smp_load_acquire(&sampled);

    seq_printf(out, "%d %lu\n", ready, READ_ONCE(sync_probe.nmissed));
    for (i = 0; i < TARGETS; ++i) {
        struct observed *p = &pages[i];

        seq_printf(out, "%llu %lld %lld %lld %lld %lld %d %d %d %d %lld\n",
                   sectors[i], atomic64_read(&p->read), atomic64_read(&p->before),
                   atomic64_read(&p->during), atomic64_read(&p->completed),
                   atomic64_read(&p->errors), ready ? p->dirty : -1, ready ? p->wb : -1,
                   ready ? p->mapped : -1, ready ? p->pinned : -1, ready ? p->gpa : -1LL);
    }
    return 0;
}

static void drop_files(void)
{
    int i;

    for (i = 0; i < 2; ++i) {
        if (files[i]) {
            iput(files[i]);
            mntput(mounts[i]);
        }
    }
}

static int __init start(void)
{
    int i, j, ret = -EINVAL;

    if (PAGE_SIZE != 4096 || count != TARGETS)
        return -EINVAL;
    for (i = 0; i < TARGETS; ++i) {
        if (!sectors[i] || sectors[i] % PER_PAGE)
            return -EINVAL;
        for (j = 0; j < i; ++j)
            if (sectors[i] == sectors[j])
                return -EINVAL;
        pages[i].dirty = pages[i].wb = pages[i].mapped = pages[i].pinned = -1;
        pages[i].gpa = -1;
    }
    for (i = 0; i < 2; ++i) {
        struct file *f = fget(i ? warm_fd : data_fd);

        if (!f)
            goto fail;
        files[i] = igrab(file_inode(f));
        if (files[i])
            mounts[i] = mntget(f->f_path.mnt);
        fput(f);
        if (!files[i] || !S_ISREG(files[i]->i_mode) ||
            i_size_read(files[i]) != (i ? 2 : 4096) * PAGE_SIZE)
            goto fail;
    }
    if (files[0]->i_sb != files[1]->i_sb || !files[0]->i_sb->s_bdev ||
        bdev_is_partition(files[0]->i_sb->s_bdev))
        goto fail;
    for_each_kernel_tracepoint(find_points, NULL);
    if (!tp_issue || !tp_complete) {
        ret = -ENOENT;
        goto fail;
    }
    ret = tracepoint_probe_register(tp_issue, on_issue, NULL);
    if (ret)
        goto fail;
    ret = tracepoint_probe_register(tp_complete, on_complete, NULL);
    if (ret)
        goto unregister_issue;
    ret = register_kprobe(&sync_probe);
    if (ret)
        goto unregister_complete;
    if (proc_create_single("opt19_io", 0400, NULL, show))
        return 0;
    ret = -ENOMEM;
    unregister_kprobe(&sync_probe);
unregister_complete:
    tracepoint_probe_unregister(tp_complete, on_complete, NULL);
unregister_issue:
    tracepoint_probe_unregister(tp_issue, on_issue, NULL);
    tracepoint_synchronize_unregister();
fail:
    drop_files();
    return ret;
}

static void __exit stop(void)
{
    remove_proc_entry("opt19_io", NULL);
    unregister_kprobe(&sync_probe);
    tracepoint_probe_unregister(tp_complete, on_complete, NULL);
    tracepoint_probe_unregister(tp_issue, on_issue, NULL);
    tracepoint_synchronize_unregister();
    drop_files();
}
module_init(start);
module_exit(stop);
MODULE_DESCRIPTION("opt19 guest request and first freeze observations");
MODULE_LICENSE("GPL");
