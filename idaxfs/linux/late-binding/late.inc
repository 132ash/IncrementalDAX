// SPDX-License-Identifier: GPL-2.0-only
/* One attempt in one VM. The only transferable GPA is fixed by the
 * Firecracker x86 layout (8 GiB DRAM plus the 1 GiB PCI hole). Never send
 * addresses to the host. The extra folio ref prevents migration and reuse
 * until the synchronous host acknowledgement. */
#include <linux/idax_late.h>
#include <linux/memblock.h>
#include <linux/moduleparam.h>
#include <crypto/sha2.h>

#define LATE_END (9ULL << 30)
#define LATE_PFN ((LATE_END >> PAGE_SHIFT) - 1)
unsigned int idax_late_mode;

static DEFINE_SPINLOCK(late_lock);
static struct {
	struct folio *held;
	struct bio *bio;
	struct ext4_io_end *io;
	dev_t dev;
	unsigned long ino;
	u32 generation;
	bool reserved, claimed, delayed, full, stale, new, unwritten;
	bool exclusive, submitted, converted, truncated, fallback, error;
	unsigned int refs, released, op, reply;
	u64 block, reserved_blocks;
	u64 select_ns, write_ns, alloc_ns, request_ns, ack_ns, done_ns, convert_ns;
	u8 digest[SHA256_DIGEST_SIZE];
} late;

void __init idax_late_reserve(void)
{
	phys_addr_t start = LATE_END - PAGE_SIZE;

	if (PAGE_SIZE == 4096 && memblock_end_of_DRAM() == LATE_END &&
	    memblock_is_region_memory(start, PAGE_SIZE) &&
	    !memblock_is_region_reserved(start, PAGE_SIZE) &&
	    !memblock_reserve(start, PAGE_SIZE))
		late.reserved = true;
}

int idax_late_set(const char *value, const struct kernel_param *kp)
{
	unsigned int mode;

	if (kstrtouint(value, 0, &mode) || mode > 3)
		return -EINVAL;
	if (idax_late_mode)
		return mode == idax_late_mode ? 0 : -EBUSY;
	if (mode && (!late.reserved || num_online_cpus() != 2 ||
		     !PageReserved(pfn_to_page(LATE_PFN))))
		return -ENODEV;
	WRITE_ONCE(idax_late_mode, mode);
	return 0;
}

int idax_late_stats(char *buf, const struct kernel_param *kp)
{
	unsigned long flags;
	typeof(late) s;

	spin_lock_irqsave(&late_lock, flags);
	s = late;
	spin_unlock_irqrestore(&late_lock, flags);
	return sysfs_emit(buf,
		"reserved=%u mode=%u held=%u ino=%lu generation=%u index=0 pfn=%llu "
		"delayed=%u full=%u sha256=%*phN block=%llu new=%u unwritten=%u "
		"refs=%u exclusive=%u stale=%u op=%u reply=%u submitted=%u "
		"converted=%u truncated=%u fallback=%u error=%u "
		"reserved_blocks=%llu released=%u select_ns=%llu write_ns=%llu "
		"alloc_ns=%llu request_ns=%llu ack_ns=%llu done_ns=%llu convert_ns=%llu\n",
		s.reserved, idax_late_mode, !!s.held, s.ino, s.generation, LATE_PFN,
		s.delayed, s.full, SHA256_DIGEST_SIZE, s.digest, s.block, s.new, s.unwritten,
		s.refs, s.exclusive, s.stale, s.op, s.reply, s.submitted,
		s.converted, s.truncated, s.fallback, s.error, s.reserved_blocks,
		s.released, s.select_ns, s.write_ns, s.alloc_ns, s.request_ns,
		s.ack_ns, s.done_ns, s.convert_ns);
}

static bool late_disk(struct super_block *sb)
{
	return sb->s_idax_catalog && sb->s_bdev && !bdev_is_partition(sb->s_bdev) &&
		!strcmp(sb->s_bdev->bd_disk->disk_name, "vdb");
}

static bool late_same(struct inode *inode)
{
	return inode->i_ino == late.ino && inode->i_generation == late.generation &&
		inode->i_sb->s_dev == late.dev;
}

/* Caller holds late_lock. A nonzero response to a release, a successful
 * injection, or an unknown result is fatal. No ambiguous ordinary retry. */
static int late_request(struct super_block *sb, unsigned int op)
{
	u64 reply;

	late.op = op;
	late.request_ns = ktime_get_ns();
	reply = idax_late_mmio(sb, (late.block << PAGE_SHIFT) | op);
	late.ack_ns = ktime_get_ns();
	late.reply = reply;
	late.held = NULL;
	if (reply != 0 && !(op == 1 && reply == 1)) {
		late.error = true;
		return -EIO;
	}
	return reply;
}

static void late_drop(struct inode *inode, struct folio *folio, bool truncated)
{
	unsigned long flags;

	if (folio != READ_ONCE(late.held))
		return;
	spin_lock_irqsave(&late_lock, flags);
	late.truncated = truncated;
	late.fallback = !truncated;
	late_request(inode->i_sb, 0);
	spin_unlock_irqrestore(&late_lock, flags);
	folio_put(folio);
}

/* The ext4 creation bit is consumed by the first write attempt, including
 * short or unaligned attempts. Never replace an existing page-cache entry. */
static struct folio *late_begin(const struct kiocb *iocb, struct inode *inode,
				loff_t pos, unsigned int len, bool fresh)
{
	struct address_space *mapping = inode->i_mapping;
	struct super_block *sb = inode->i_sb;
	struct page *page;
	struct folio *folio;
	unsigned long flags;

	if (likely(!fresh || READ_ONCE(late.claimed)) || !iocb || pos ||
	    len != PAGE_SIZE || (iocb->ki_flags & (IOCB_DIRECT | IOCB_DONTCACHE)) ||
	    !S_ISREG(inode->i_mode) || !late_disk(sb) || i_size_read(inode) ||
	    inode->i_nlink != 1 || inode->i_blocks || !test_opt(sb, DELALLOC) ||
	    i_blocksize(inode) != PAGE_SIZE || !ext4_should_dioread_nolock(inode) ||
	    EXT4_SB(sb)->s_journal || IS_ENCRYPTED(inode) || IS_VERITY(inode) ||
	    IS_DAX(inode) || mapping_min_folio_order(mapping) || mapping_mapped(mapping) ||
	    mapping->nrpages || mapping->nr_shared || atomic_read(&inode->i_dio_count))
		return NULL;

	spin_lock_irqsave(&late_lock, flags);
	if (late.claimed) {
		spin_unlock_irqrestore(&late_lock, flags);
		return NULL;
	}
	late.claimed = true;
	late.ino = inode->i_ino;
	late.generation = inode->i_generation;
	late.dev = sb->s_dev;
	late.select_ns = ktime_get_ns();
	page = pfn_to_page(LATE_PFN);
	if (!PageReserved(page) || page_count(page) != 1 || page->mapping) {
		late.error = true;
		late_request(sb, 0);
		spin_unlock_irqrestore(&late_lock, flags);
		return NULL;
	}
	/* As in free_reserved_page(), but hand the original reference to the
	 * cache writer instead of entering the buddy allocator first. */
	ClearPageReserved(page);
	init_page_count(page);
	adjust_managed_page_count(page, 1);
	folio = page_folio(page);
	folio_get(folio);
	late.held = folio;
	spin_unlock_irqrestore(&late_lock, flags);
	if (filemap_add_folio(mapping, folio, 0,
			      mapping_gfp_mask(mapping) | __GFP_WRITE)) {
		late_drop(inode, folio, false);
		folio_put(folio);
		return NULL;
	}
	return folio;
}

static void late_prepared(struct inode *inode, struct folio *folio, int ret)
{
	struct buffer_head *bh;

	if (likely(folio != READ_ONCE(late.held)))
		return;
	bh = folio_buffers(folio);
	if (ret || !bh || bh != bh->b_this_page || !buffer_delay(bh) ||
	    !buffer_new(bh) || buffer_unwritten(bh) || !buffer_mapped(bh) ||
	    bh->b_bdev != inode->i_sb->s_bdev || !folio_test_locked(folio) ||
	    folio_test_uptodate(folio) || READ_ONCE(late.full)) {
		late_drop(inode, folio, false);
		return;
	}
	spin_lock(&late_lock);
	late.delayed = true;
	late.reserved_blocks = EXT4_I(inode)->i_reserved_data_blocks;
	spin_unlock(&late_lock);
}

static void late_written(struct inode *inode, struct folio *folio,
			 loff_t pos, unsigned int copied)
{
	if (likely(folio != READ_ONCE(late.held)))
		return;
	if (pos || copied != PAGE_SIZE || !buffer_delay(folio_buffers(folio)) ||
	    !folio_test_uptodate(folio) || !folio_test_dirty(folio)) {
		late_drop(inode, folio, false);
		return;
	}
	spin_lock(&late_lock);
	sha256(folio_address(folio), PAGE_SIZE, late.digest);
	late.full = true;
	late.write_ns = ktime_get_ns();
	spin_unlock(&late_lock);
}

/* Only the successful insertion following ext4_mb_new_blocks() qualifies.
 * EXT4_MAP_NEW alone can also indicate conversion of a preallocated extent. */
void idax_late_allocated(struct inode *inode, const struct ext4_map_blocks *map, int flags)
{
	if (likely(!READ_ONCE(late.held)) || map->m_lblk || !late_same(inode))
		return;
	spin_lock(&late_lock);
	if (late.block || !(flags & EXT4_GET_BLOCKS_IO_SUBMIT))
		late.stale = true;
	late.new = !!(map->m_flags & EXT4_MAP_NEW);
	late.unwritten = !!(map->m_flags & EXT4_MAP_UNWRITTEN);
	late.block = map->m_pblk;
	late.alloc_ns = ktime_get_ns();
	spin_unlock(&late_lock);
}

bool idax_late_held(struct folio *folio)
{
	return folio == READ_ONCE(late.held);
}

/* io_submit_add_bh has isolated this page into its own write bio. It still
 * owns the folio lock. No clean, conversion, or completion shortcuts. */
int idax_late_submit(struct ext4_io_submit *io, struct folio *folio, struct buffer_head *bh)
{
	struct inode *inode = io->io_end->inode;
	struct address_space *mapping = inode->i_mapping;
	struct bio *bio = io->io_bio;
	unsigned long flags;
	u8 digest[SHA256_DIGEST_SIZE];
	int ret;
	bool freeze;

	sha256(folio_address(folio), PAGE_SIZE, digest);
	xa_lock_irqsave(&mapping->i_pages, flags);
	spin_lock(&late_lock);
	late.refs = folio_ref_count(folio);
	freeze = late_same(inode) && late.delayed && late.full && late.new &&
		late.unwritten && !late.stale && late.write_ns < late.alloc_ns &&
		(io->io_end->flag & EXT4_IO_END_UNWRITTEN) &&
		!(io->io_end->flag & EXT4_IO_END_FAILED) &&
		folio->mapping == mapping && !folio->index && folio_pfn(folio) == LATE_PFN &&
		folio_test_locked(folio) && folio_test_writeback(folio) &&
		!folio_test_dirty(folio) && !folio_mapped(folio) && !mapping_mapped(mapping) &&
		!folio_maybe_dma_pinned(folio) && !folio_test_mlocked(folio) &&
		!atomic_read(&inode->i_dio_count) && !atomic_read(&bh->b_count) &&
		i_size_read(inode) >= PAGE_SIZE && bh->b_blocknr == late.block &&
		late.block && late.block < sb_bdev_nr_blocks(inode->i_sb) &&
		bh->b_bdev == inode->i_sb->s_bdev && bio->bi_bdev == bh->b_bdev &&
		bio->bi_iter.bi_sector == (late.block << 3) &&
		bio->bi_iter.bi_size == PAGE_SIZE && bio_op(bio) == REQ_OP_WRITE &&
		!(bio->bi_opf & (REQ_FUA | REQ_PREFLUSH)) &&
		!memcmp(late.digest, digest, sizeof(digest)) &&
		/* Page cache, buffer ring, ext4 lookup, one experimental hold. */
		folio_ref_freeze(folio, 4);
	late.exclusive = freeze;
	ret = late_request(inode->i_sb, freeze ? idax_late_mode - 1 : 0);
	if (freeze)
		folio_ref_unfreeze(folio, 4);
	late.bio = bio;
	late.io = io->io_end;
	late.submitted = !ret;
	late.fallback = !freeze || (!ret && idax_late_mode != 1);
	spin_unlock(&late_lock);
	xa_unlock_irqrestore(&mapping->i_pages, flags);
	folio_put(folio);
	return ret;
}

void idax_late_completed(struct bio *bio)
{
	unsigned long flags;

	if (likely(bio != READ_ONCE(late.bio)))
		return;
	spin_lock_irqsave(&late_lock, flags);
	late.done_ns = ktime_get_ns();
	late.error |= !!bio->bi_status;
	late.bio = NULL;
	spin_unlock_irqrestore(&late_lock, flags);
}

void idax_late_converted(struct ext4_io_end *io, int ret)
{
	if (likely(io != READ_ONCE(late.io)))
		return;
	spin_lock(&late_lock);
	late.converted = !ret && (io->flag & EXT4_IO_END_UNWRITTEN) && late.done_ns;
	late.error |= !!ret;
	late.convert_ns = ktime_get_ns();
	late.io = NULL;
	spin_unlock(&late_lock);
}

/* Called after sync_filesystem and before root capture. If no write was
 * eligible, release the unused reservation. Never publish after uncertainty. */
int idax_late_freeze(struct super_block *sb)
{
	bool unused = false;
	int ret = 0;

	if (!READ_ONCE(idax_late_mode) || !late_disk(sb))
		return 0;
	spin_lock(&late_lock);
	if (!late.claimed) {
		late.claimed = true;
		unused = true;
		late_request(sb, 0);
	}
	if (late.held || late.error || late.bio || late.io ||
	    (late.reply == 1 && !late.converted))
		ret = -EIO;
	spin_unlock(&late_lock);
	if (unused && !ret)
		free_reserved_page(pfn_to_page(LATE_PFN));
	return ret;
}
