// SPDX-License-Identifier: GPL-2.0-only
/* Private ownership diagnostics on the locked ext4 guest with 4 KiB blocks.
 * All positions handed to the block layer are in 512-byte sectors. */
#include <linux/blk-mq.h>
#include <linux/buffer_head.h>
#include <../fs/ext4/ext4.h>

static struct record marker(struct super_block *sb, char kind)
{
	return (struct record) {
		.kind = kind, .offset = ktime_get_ns(), .length = sb->s_blocksize,
		.inode = MAJOR(sb->s_dev), .generation = MINOR(sb->s_dev),
		.extra = (!!test_opt(sb, DELALLOC)) | (!!test_opt(sb, DIOREAD_NOLOCK) << 1) |
			 (!!EXT4_SB(sb)->s_journal << 2),
	};
}

static void extent_result(void *tag, struct inode *inode, unsigned flags,
			  struct ext4_map_blocks *map, int ret)
{
	u32 attrs;

	if (!relevant(inode) || ret <= 0 || !(flags & EXT4_GET_BLOCKS_CREATE))
		return;
	attrs = (!!(map->m_flags & EXT4_MAP_NEW)) |
		(!!(map->m_flags & EXT4_MAP_UNWRITTEN) << 1) |
		(!!(flags & EXT4_GET_BLOCKS_IO_SUBMIT) << 2);
	/* Keep the logical start, physical start and actual extent length. */
	append(event(inode, 'M', ((u64)map->m_lblk << 32) | (u32)ret,
		     map->m_pblk << (inode->i_blkbits - 9), attrs));
}

/* Pre-bio observation only. A full buffer might still fail to join a bio.
 * BH_Unwritten may already have been cleared by mpage_process_page_bufs.
 * Preserve both the mapping result and the io_end conversion obligation. */
static void observe_submit(struct ext4_io_submit *io, struct folio *f, size_t len)
{
	struct inode *inode = f->mapping->host;
	struct buffer_head *bh;
	u32 attrs;

	if (!relevant(inode))
		return;
	bh = folio_buffers(f);
	attrs = !!(io->io_end->flag & EXT4_IO_END_UNWRITTEN);
	if (!bh || folio_order(f) || bh->b_size != PAGE_SIZE || !buffer_dirty(bh) ||
	    !buffer_mapped(bh) || buffer_delay(bh) || buffer_unwritten(bh) ||
	    bh->b_bdev != inode->i_sb->s_bdev || IS_ENCRYPTED(inode))
		attrs |= 2;
#ifdef IDAX_BRANCHES
	{
		struct fingerprint fp = { .eof = i_size_read(inode) };

		if (!(attrs & 2) && folio_test_uptodate(f))
			fingerprint(&fp, inode, f, len);
		append_fingerprint(&fp, event(inode, 'b', f->index,
					     attrs & 2 ? 0 : bh->b_blocknr << 3, attrs));
	}
#else
	append(event(inode, 'b', f->index, attrs & 2 ? 0 : bh->b_blocknr << 3, attrs));
#endif
}

static void root_write(struct request *rq, char kind, u32 bytes, blk_status_t status)
{
	if (!rq->q->disk || disk_devt(rq->q->disk) != MKDEV(major_id, minor_id))
		return;
#ifdef IDAX_FILE_RQ
	/* Preserve Q/K/J for writes. Lower case means read, !/=/? means flush. */
	if (req_op(rq) == REQ_OP_READ)
		kind += 'a' - 'A';
	else if (req_op(rq) == REQ_OP_FLUSH)
		kind = kind == 'Q' ? '!' : kind == 'K' ? '=' : '?';
	else
#endif
	if (req_op(rq) != REQ_OP_WRITE)
		return;
	append((struct record) {
		.kind = kind, .offset = blk_rq_pos(rq), .length = bytes,
#ifdef IDAX_FILE_RQ
		.inode = !!(rq->cmd_flags & REQ_FUA),
		.generation = !!(rq->cmd_flags & REQ_PREFLUSH),
#endif
		.extra = (__force u32)status,
	});
}

static void root_issue(void *unused, struct request *rq)
{
	root_write(rq, 'Q', blk_rq_bytes(rq), BLK_STS_OK);
}

static void root_complete(void *unused, struct request *rq, blk_status_t error, unsigned int bytes)
{
	root_write(rq, 'K', bytes, error);
}

static void root_requeue(void *unused, struct request *rq)
{
	root_write(rq, 'J', blk_rq_bytes(rq), BLK_STS_OK);
}
