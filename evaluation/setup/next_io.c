// SPDX-License-Identifier: GPL-2.0-only
/* Diagnostic guest only. One window per root thaw. The next restored branch
 * reads the previous window, without opening or synchronizing any user file.
 * All clocks refer to the guest. RQ counts are dispatch attempts, not bios,
 * host layer records, or physical device operations. */
#include <linux/backing-dev.h>
#include <linux/blk-mq.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/hash.h>
#include <linux/kprobes.h>
#include <linux/module.h>
#include <linux/mount.h>
#include <linux/pagemap.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/tracepoint.h>
#include <linux/vmalloc.h>
#include <../fs/ext4/ext4.h>

static int root_fd = -1;
module_param(root_fd, int, 0400);
static bool blocks;
module_param(blocks, bool, 0400);
/* Two independent bits per generation per guest block. Never reuse old
 * bits or clear a large map under the freeze lock. Up to 128 GiB of disk. */
static u8 *block_map;
static size_t block_limit;
static struct vfsmount *mnt;
static struct super_block *root;
static DEFINE_SPINLOCK(guard);

enum phase { BEFORE, DRAIN, SYNC, FINISH, FROZEN, THAW, PHASES };
static const char *const phases[] = { "before", "drain", "sync", "finish", "frozen", "thaw" };
enum kind { READ_IO, JOURNAL, META, BDEV, DATA, UNKNOWN, FLUSH, OTHER, KINDS };
static const char *const kinds[] = {
    "read", "journal", "marked_meta", "bdev", "file", "unknown_write", "flush", "other"
};
/* Probe both exported entry points. GCC can tail-call do_freeze_super.part.0
 * directly from freeze_super, bypassing the do_freeze_super symbol. */
enum timer_id {
    FREEZE_SB, FREEZE_MEM, SYNC_FS, WRITEBACK, SYNC_INODES, EXT_SYNC, SYNC_BDEV_NOWAIT, SYNC_BDEV,
    EXT_FREEZE, EXT_UNFREEZE, THAW_SB, J_FLUSH, J_WAIT, B_FLUSH, FSYNC, EXT_FSYNC, TIMERS
};
static const char *const names[] = {
    "freeze_super", "freeze_super_memory", "sync_filesystem", "writeback_inodes_sb", "sync_inodes_sb",
    "ext4_sync_fs", "sync_blockdev_nowait", "sync_blockdev", "ext4_freeze", "ext4_unfreeze",
    "thaw_super", "jbd2_journal_flush", "jbd2_log_wait_commit", "blkdev_issue_flush",
    "vfs_fsync_range", "ext4_sync_file"
};
static struct kretprobe probes[TIMERS];

struct duration {
    u64 count, total, longest;
};
struct requests {
    u64 count, bytes, largest, bins[6], meta, preflush, fua;
    u64 partial, errors, requeued;
    struct duration wait, service;
    u64 successful, completed_bytes, completed_max, completed_bins[6];
};
struct stage {
    u64 elapsed, dirty, wb, start_depth, end_depth, peak_depth, busy, depth_ns;
    u64 peak_writes, write_busy, write_depth_ns;
    u64 bio_preflush, bio_fua, commits, blocks_logged;
    struct requests req[KINDS];
    struct duration calls[TIMERS];
};
struct window {
    struct stage phases[PHASES];
    u64 generation, copies, last_copy_ns, unlinked, unlink_errors, fsync_errors;
    u64 overflow, no_issue, zero_no_issue, partial_cut, failed, memory;
    s64 gap;
    u64 dirty_end, wb_end;
    u64 full, unique, repeat, cross, cross_unique, untracked, unaligned, after_cut;
    u64 before_blocks, freeze_blocks;
};
static struct window live, done;
static enum phase phase;
static u64 stamp, depth, writes;
static struct task_struct *freezer;

static void record(struct duration *d, u64 dt)
{
    d->count++;
    d->total += dt;
    d->longest = max(d->longest, dt);
}

/* Read the fixed internal journal's block map once at module load. ext4_bmap
 * can wait on a dirty inode, so never call it on a dirty mapping. An incomplete
 * or external map provides no sector classification. */
static struct { sector_t first, end; } log_extent[128];
static unsigned int extents;

static void map_journal(void)
{
    journal_t *j = EXT4_SB(root)->s_journal;
    struct inode *inode;
    unsigned int i, n = 0, shift = root->s_blocksize_bits - SECTOR_SHIFT;
    u64 blocks;

    if (!j || j->j_dev != root->s_bdev || !j->j_inode)
        return;
    inode = j->j_inode;
    blocks = i_size_read(inode) >> root->s_blocksize_bits;
    if (blocks > 262144 || mapping_tagged(inode->i_mapping, PAGECACHE_TAG_DIRTY))
        return;
    for (i = 0; i < blocks; i++) {
        sector_t block = i;

        if (bmap(inode, &block) || !block)
            return;
        if (!n || log_extent[n - 1].end != block << shift) {
            if (n == ARRAY_SIZE(log_extent))
                return;
            log_extent[n++].first = block << shift;
        }
        log_extent[n - 1].end = (block + 1) << shift;
    }
    extents = n;
}

static enum kind classify(struct request *rq)
{
    sector_t start = blk_rq_pos(rq), end = start + blk_rq_sectors(rq);
    struct req_iterator iter;
    struct bio_vec bvec;
    enum kind kind = UNKNOWN;
    unsigned int i;

    switch (req_op(rq)) {
    case REQ_OP_READ: return READ_IO;
    case REQ_OP_FLUSH: return FLUSH;
    case REQ_OP_WRITE: break;
    default: return OTHER;
    }
    for (i = 0; i < extents; i++) {
        if (start >= log_extent[i].end || end <= log_extent[i].first)
            continue;
        return start >= log_extent[i].first && end <= log_extent[i].end ? JOURNAL : UNKNOWN;
    }
    if (rq->cmd_flags & REQ_META)
        return META;
    /* A block-device mapping is a separate proxy, not proof of metadata.
     * Only claim regular file backing for writeback pages with a stable
     * mapping. Mixed, anonymous and direct I/O buffers stay unattributed. */
    rq_for_each_segment(bvec, rq, iter) {
        struct folio *f = page_folio(bvec.bv_page);
        struct address_space *mapping = READ_ONCE(f->mapping);
        enum kind part;

        if (mapping == root->s_bdev->bd_mapping)
            part = BDEV;
        else if (mapping && !((unsigned long)mapping & FOLIO_MAPPING_FLAGS) &&
                 folio_test_writeback(f) && mapping == READ_ONCE(f->mapping) &&
                 mapping->host && mapping->host->i_sb == root && S_ISREG(mapping->host->i_mode))
            part = DATA;
        else
            return UNKNOWN;
        if (kind != UNKNOWN && kind != part)
            return UNKNOWN;
        kind = part;
    }
    return kind;
}

/* Busy time is the union of guest dispatch-to-completion intervals in each
 * phase. The integral of queue depth is separate. An attempt's byte count
 * and full latency are attributed to the phase where it was issued. */
static u64 advance(void)
{
    struct stage *s = &live.phases[phase];
    u64 now = ktime_get_ns(), dt = now - stamp;

    stamp = now;
    s->elapsed += dt;
    if (depth) {
        s->busy += dt;
        s->depth_ns += dt * depth;
    }
    if (writes) {
        s->write_busy += dt;
        s->write_depth_ns += dt * writes;
    }
    return now;
}

static void sample(u64 *dirty, u64 *wb)
{
    struct bdi_writeback *b;

    *dirty = *wb = 0;
    rcu_read_lock();
    list_for_each_entry_rcu(b, &root->s_bdi->wb_list, bdi_node) {
        *dirty += wb_stat_sum(b, WB_RECLAIMABLE);
        *wb += wb_stat_sum(b, WB_WRITEBACK);
    }
    rcu_read_unlock();
}

static void enter_phase(enum phase next)
{
    struct stage *s = &live.phases[next];

    live.phases[phase].end_depth = depth;
    phase = next;
    s->start_depth = s->peak_depth = depth;
    s->peak_writes = writes;
    sample(&s->dirty, &s->wb);
}

#define TABLE_BITS 11
static struct attempt {
    struct request *rq;
    u64 start;
    enum phase phase;
    enum kind kind;
    unsigned int bytes;
    bool failed;
    sector_t sector;
} inflight[1 << TABLE_BITS];

static void record_blocks(const struct attempt *a)
{
    u64 first = DIV_ROUND_UP_ULL(a->sector, 8);
    u64 end = (a->sector + (a->bytes >> SECTOR_SHIFT)) / 8;
    u64 count = end > first ? end - first : 0;
    u8 before, freezing;

    if (phase >= FROZEN) {
        live.after_cut += a->bytes;
        return;
    }
    live.unaligned += a->bytes - count * 4096;
    live.full += count;
    if (phase == BEFORE)
        live.before_blocks += count;
    else
        live.freeze_blocks += count;
    if (live.generation > 4) {
        live.untracked += count;
        return;
    }
    before = 1U << (2 * (live.generation - 1));
    freezing = before << 1;
    while (first < end) {
        u8 old;
        if (first >= block_limit) {
            live.untracked += end - first;
            return;
        }
        old = READ_ONCE(block_map[first]);
        if (old & (before | freezing))
            live.repeat++;
        else
            live.unique++;
        if (phase != BEFORE && (old & before)) {
            live.cross++;
            live.cross_unique += !(old & freezing);
        }
        WRITE_ONCE(block_map[first], old | (phase == BEFORE ? before : freezing));
        first++;
    }
}

static ssize_t read_map(struct file *file, char __user *dst, size_t len, loff_t *pos)
{
    return simple_read_from_buffer(dst, len, pos, block_map, block_limit);
}

static const struct proc_ops map_ops = { .proc_read = read_map, .proc_lseek = default_llseek };

static struct attempt *lookup(struct request *rq)
{
    unsigned int i, index = hash_ptr(rq, TABLE_BITS);
    struct attempt *empty = NULL;

    for (i = 0; i < 16; i++) {
        struct attempt *a = &inflight[(index + i) & (ARRAY_SIZE(inflight) - 1)];
        if (a->rq == rq)
            return a;
        if (!a->rq && !empty)
            empty = a;
    }
    return empty;
}

static bool root_rq(struct request *rq)
{
    return rq->q->disk && disk_devt(rq->q->disk) == root->s_dev;
}

static unsigned int size_bin(unsigned int size)
{
    return !size ? 0 : size <= 4096 ? 1 : size <= 16384 ? 2 :
           size <= 65536 ? 3 : size <= 131072 ? 4 : 5;
}

static void issue(void *unused, struct request *rq)
{
    struct requests *r;
    struct attempt *a;
    struct stage *s;
    enum kind k;
    unsigned long flags;
    u64 now, size = blk_rq_bytes(rq);

    if (!root_rq(rq))
        return;
    k = classify(rq);
    spin_lock_irqsave(&guard, flags);
    now = advance();
    s = &live.phases[phase];
    r = &s->req[k];
    r->count++;
    r->bytes += size;
    r->largest = max(r->largest, size);
    r->bins[size_bin(size)]++;
    r->meta += !!(rq->cmd_flags & REQ_META);
    r->preflush += !!(rq->cmd_flags & REQ_PREFLUSH);
    r->fua += !!(rq->cmd_flags & REQ_FUA);
    /* Can include plug time, data barriers and previous requeue attempts. */
    if ((rq->rq_flags & RQF_IO_STAT) && rq->start_time_ns && rq->start_time_ns <= now)
        record(&r->wait, now - rq->start_time_ns);
    a = lookup(rq);
    if (!a || a->rq) {
        live.overflow++;
    } else {
        *a = (struct attempt){rq, now, phase, k, size, false, blk_rq_pos(rq)};
        depth++;
        if (k >= JOURNAL && k <= UNKNOWN)
            writes++;
        s->peak_depth = max(s->peak_depth, depth);
        s->peak_writes = max(s->peak_writes, writes);
    }
    spin_unlock_irqrestore(&guard, flags);
}

static void end_attempt(struct request *rq, blk_status_t error, unsigned int bytes, bool retry)
{
    unsigned long flags;
    struct attempt *a;
    struct requests *r;
    u64 now;

    if (!root_rq(rq))
        return;
    spin_lock_irqsave(&guard, flags);
    a = lookup(rq);
    if (!a || !a->rq) {
        /* blk-flush also completes the original logical request after the
         * dispatch of the separate flush. Such zero-byte events have no
         * corresponding issue and must never count as a second flush. */
        if (!retry && !bytes && !error)
            live.zero_no_issue++;
        else
            live.no_issue++;
        goto out;
    }
    r = &live.phases[a->phase].req[a->kind];
    r->errors += !!error;
    a->failed |= !!error;
    if (!retry && bytes < blk_rq_bytes(rq)) {
        r->partial++;
        goto out;
    }
    now = advance();
    if (retry) {
        r->requeued++;
    } else {
        record(&r->service, now - a->start);
        /* virtblk_prep_rq starts attempts before the ring has accepted
         * the batch. Count the full length only on a successful final
         * completion, including any earlier partial completions once. */
        if (!a->failed) {
            r->successful++;
            r->completed_bytes += a->bytes;
            r->completed_max = max(r->completed_max, (u64)a->bytes);
            r->completed_bins[size_bin(a->bytes)]++;
            if (block_map && a->kind >= JOURNAL && a->kind <= UNKNOWN)
                record_blocks(a);
        }
    }
    a->rq = NULL;
    depth--;
    if (a->kind >= JOURNAL && a->kind <= UNKNOWN)
        writes--;
out:
    spin_unlock_irqrestore(&guard, flags);
}

static void on_complete(void *unused, struct request *rq, blk_status_t error, unsigned int bytes)
{
    end_attempt(rq, error, bytes, false);
}

static void requeue(void *unused, struct request *rq)
{
    end_attempt(rq, BLK_STS_OK, 0, true);
}

static void bio_queue(void *unused, struct bio *bio)
{
    unsigned long flags;

    if (!(bio->bi_opf & (REQ_PREFLUSH | REQ_FUA)) || bio->bi_bdev != root->s_bdev)
        return;
    spin_lock_irqsave(&guard, flags);
    live.phases[phase].bio_preflush += !!(bio->bi_opf & REQ_PREFLUSH);
    live.phases[phase].bio_fua += !!(bio->bi_opf & REQ_FUA);
    spin_unlock_irqrestore(&guard, flags);
}

static void commit(void *unused, dev_t dev, tid_t tid, struct transaction_run_stats_s *stats)
{
    unsigned long flags;

    if (dev != root->s_dev)
        return;
    spin_lock_irqsave(&guard, flags);
    live.phases[phase].commits++;
    live.phases[phase].blocks_logged += stats->rs_blocks_logged;
    spin_unlock_irqrestore(&guard, flags);
}

static void unlink_exit(void *unused, struct dentry *dentry, int ret)
{
    unsigned long flags;

    if (dentry->d_sb != root)
        return;
    spin_lock_irqsave(&guard, flags);
    if (ret)
        live.unlink_errors++;
    else
        live.unlinked++;
    spin_unlock_irqrestore(&guard, flags);
}

/* ext4's tracepoint sees bytes copied at write_end. This is a timestamp
 * proxy only, not a syscall return value or number of successful writes. */
static void copied_end(void *unused, struct inode *inode, loff_t pos, unsigned int len,
                       unsigned int copied)
{
    unsigned long flags;

    if (!copied || inode->i_sb != root || !S_ISREG(inode->i_mode))
        return;
    spin_lock_irqsave(&guard, flags);
    if (phase == BEFORE) {
        live.copies++;
        live.last_copy_ns = ktime_get_ns();
    }
    spin_unlock_irqrestore(&guard, flags);
}

static struct {
    const char *name;
    void *fn;
    struct tracepoint *tp;
} hooks[] = {
    { "block_rq_issue", issue }, { "block_rq_complete", on_complete },
    { "block_rq_requeue", requeue }, { "block_bio_queue", bio_queue },
    { "jbd2_run_stats", commit }, { "ext4_unlink_exit", unlink_exit },
    { "ext4_write_end", copied_end }, { "ext4_da_write_end", copied_end },
    { "ext4_journalled_write_end", copied_end },
};

static void find_point(struct tracepoint *tp, void *unused)
{
    unsigned int i;
    for (i = 0; i < ARRAY_SIZE(hooks); i++)
        if (!strcmp(tp->name, hooks[i].name))
            hooks[i].tp = tp;
}

struct call {
    u64 start;
    enum phase phase;
};

static int entry(struct kretprobe_instance *ri, struct pt_regs *regs)
{
    enum timer_id id = get_kretprobe(ri) - probes;
    struct call *c = (void *)ri->data;
    void *arg = (void *)regs_get_kernel_argument(regs, 0);
    unsigned long flags;

    switch (id) {
    case FSYNC:
    case EXT_FSYNC:
        if (file_inode((struct file *)arg)->i_sb != root)
            return 1;
        break;
    case J_WAIT:
    case J_FLUSH:
        if (arg != EXT4_SB(root)->s_journal)
            return 1;
        break;
    case B_FLUSH:
    case SYNC_BDEV:
    case SYNC_BDEV_NOWAIT:
        if (arg != root->s_bdev)
            return 1;
        break;
    default:
        if (arg != root)
            return 1;
    }
    spin_lock_irqsave(&guard, flags);
    c->start = advance();
    if ((id == FREEZE_SB || id == FREEZE_MEM) && phase == BEFORE) {
        freezer = current;
        live.gap = live.last_copy_ns ? (s64)(stamp - live.last_copy_ns) : -1;
        live.memory = id == FREEZE_MEM;
        enter_phase(DRAIN);
    } else if (id == SYNC_FS && current == freezer && phase == DRAIN) {
        enter_phase(SYNC);
    } else if (id == THAW_SB && phase == FROZEN) {
        enter_phase(THAW);
    }
    c->phase = phase;
    spin_unlock_irqrestore(&guard, flags);
    return 0;
}

static int leave(struct kretprobe_instance *ri, struct pt_regs *regs)
{
    enum timer_id id = get_kretprobe(ri) - probes;
    struct call *c = (void *)ri->data;
    unsigned long flags;
    int ret = regs_return_value(regs);
    u64 now;

    spin_lock_irqsave(&guard, flags);
    now = advance();
    record(&live.phases[c->phase].calls[id], now - c->start);
    if (id == FSYNC && ret)
        live.fsync_errors++;
    if (id == SYNC_FS && current == freezer && phase == SYNC) {
        enter_phase(FINISH);
    } else if ((id == FREEZE_SB || id == FREEZE_MEM) && current == freezer) {
        freezer = NULL;
        if (ret || phase != FINISH)
            live.failed++;
        enter_phase(ret ? BEFORE : FROZEN);
    } else if (id == THAW_SB && phase == THAW) {
        if (ret) {
            live.failed++;
            enter_phase(FROZEN);
        } else {
            live.phases[THAW].end_depth = live.partial_cut = depth;
            sample(&live.dirty_end, &live.wb_end);
            done = live;
            memset(&live, 0, sizeof(live));
            live.generation = done.generation + 1;
            if (depth) {
                /* Do not misattribute a late completion to the next cut. */
                memset(inflight, 0, sizeof(inflight));
                depth = writes = 0;
            }
            enter_phase(BEFORE);
        }
    }
    spin_unlock_irqrestore(&guard, flags);
    return 0;
}

static int show(struct seq_file *out, void *unused)
{
    struct window *w;
    unsigned int i, j;
    unsigned long flags, missed = 0;

    w = kvmalloc(sizeof(*w), GFP_KERNEL);
    if (!w)
        return -ENOMEM;
    spin_lock_irqsave(&guard, flags);
    *w = done;
    spin_unlock_irqrestore(&guard, flags);
    for (i = 0; i < TIMERS; i++)
        missed += READ_ONCE(probes[i].nmissed) + READ_ONCE(probes[i].kp.nmissed);
    seq_printf(out, "cut %llu %llu %u %lu %llu %lld %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu\n",
               w->generation, w->memory, extents, missed, w->copies, w->gap, w->unlinked,
               w->unlink_errors, w->fsync_errors, w->overflow, w->no_issue, w->zero_no_issue,
               w->partial_cut, w->failed, w->dirty_end, w->wb_end);
    if (block_map)
        seq_printf(out, "blocks %llu %zu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu\n",
                   w->generation, block_limit, w->full, w->unique, w->repeat, w->cross,
                   w->cross_unique, w->untracked, w->unaligned, w->after_cut,
                   w->before_blocks, w->freeze_blocks);
    for (i = 0; i < PHASES && w->generation; i++) {
        struct stage *s = &w->phases[i];

        seq_printf(out, "phase %s %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu\n",
                   phases[i], s->elapsed, s->dirty, s->wb, s->start_depth, s->end_depth,
                   s->peak_depth, s->busy, s->depth_ns, s->peak_writes, s->write_busy,
                   s->write_depth_ns, s->bio_preflush, s->bio_fua, s->commits, s->blocks_logged);
        for (j = 0; j < TIMERS; j++) {
            struct duration *d = &s->calls[j];
            if (d->count)
                seq_printf(out, "call %s %s %llu %llu %llu\n",
                           phases[i], names[j], d->count, d->total, d->longest);
        }
        for (j = 0; j < KINDS; j++) {
            struct requests *r = &s->req[j];

            if (!r->count)
                continue;
            seq_printf(out, "rq %s %s %llu %llu %llu %llu %llu %llu %llu %llu %llu "
                       "%llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu "
                       "%llu %llu %llu %llu %llu %llu %llu %llu %llu\n",
                       phases[i], kinds[j], r->count, r->bytes, r->largest, r->bins[0],
                       r->bins[1], r->bins[2], r->bins[3], r->bins[4], r->bins[5],
                       r->meta, r->preflush, r->fua, r->partial, r->errors, r->requeued,
                       r->wait.count, r->wait.total, r->wait.longest,
                       r->service.count, r->service.total, r->service.longest,
                       r->successful, r->completed_bytes, r->completed_max,
                       r->completed_bins[0], r->completed_bins[1], r->completed_bins[2],
                       r->completed_bins[3], r->completed_bins[4], r->completed_bins[5]);
        }
    }
    kvfree(w);
    return 0;
}

static int nr_points, nr_probes;

static void detach(void)
{
    while (nr_probes)
        unregister_kretprobe(&probes[--nr_probes]);
    while (nr_points) {
        nr_points--;
        tracepoint_probe_unregister(hooks[nr_points].tp, hooks[nr_points].fn, NULL);
    }
    tracepoint_synchronize_unregister();
    if (block_map) {
        remove_proc_entry("opt19_next_blocks", NULL);
        vfree(block_map);
    }
    mntput(mnt);
}

static int __init start(void)
{
    struct file *f = fget(root_fd);
    int ret;

    if (!f)
        return -EBADF;
    root = file_inode(f)->i_sb;
    mnt = mntget(f->f_path.mnt);
    fput(f);
    if (PAGE_SIZE != 4096 || strcmp(root->s_type->name, "ext4") || !root->s_bdev ||
        bdev_is_partition(root->s_bdev)) {
        mntput(mnt);
        return -EINVAL;
    }
    if (blocks) {
        block_limit = min_t(u64, bdev_nr_sectors(root->s_bdev) / 8, 32U << 20);
        block_map = vzalloc(block_limit);
        if (!block_map || !proc_create("opt19_next_blocks", 0400, NULL, &map_ops)) {
            vfree(block_map);
            mntput(mnt);
            return -ENOMEM;
        }
    }
    map_journal();
    live.generation = 1;
    stamp = ktime_get_ns();
    enter_phase(BEFORE);
    for_each_kernel_tracepoint(find_point, NULL);
    for (; nr_points < ARRAY_SIZE(hooks); nr_points++) {
        ret = -ENOENT;
        if (hooks[nr_points].tp)
            ret = tracepoint_probe_register(hooks[nr_points].tp, hooks[nr_points].fn, NULL);
        if (ret) {
            pr_err("next_io: tracepoint %s failed (%d)\n", hooks[nr_points].name, ret);
            goto fail;
        }
    }
    for (; nr_probes < TIMERS; nr_probes++) {
        struct kretprobe *p = &probes[nr_probes];

        p->kp.symbol_name = names[nr_probes];
        p->entry_handler = entry;
        p->handler = leave;
        p->data_size = sizeof(struct call);
        p->maxactive = 64;
        ret = register_kretprobe(p);
        if (ret) {
            pr_err("next_io: kretprobe %s failed (%d)\n", names[nr_probes], ret);
            goto fail;
        }
    }
    if (proc_create_single("opt19_next_io", 0400, NULL, show))
        return 0;
    ret = -ENOMEM;
fail:
    detach();
    return ret;
}

static void __exit stop(void)
{
    remove_proc_entry("opt19_next_io", NULL);
    detach();
}
module_init(start);
module_exit(stop);
MODULE_DESCRIPTION("opt19 ext4 freeze and guest root block diagnostics");
MODULE_LICENSE("GPL");
