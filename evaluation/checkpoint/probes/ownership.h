/* SPDX-License-Identifier: GPL-2.0 */
/* Diagnostic guest, 4 KiB ext4. Observe the ordinary folios still present
 * between SB_FREEZE_PAGEFAULT and sync_filesystem(). Background writeback
 * can still race this walk. No inode, folio or buffer survives the callback.
 */
#include <linux/blkdev.h>
#include <linux/buffer_head.h>
#include <linux/hash.h>
#include <linux/magic.h>

#define CENSUS_BITS 15
#define CENSUS_ENTRIES 1250000U
#define CENSUS_NS (500ULL * NSEC_PER_MSEC)

/* The probe is bound to a single s_dev. Zero is not an ext4 inode number.
 * Bound collision work on the write path and fail the window on any loss. */
static u64 census_keys[1U << CENSUS_BITS];
static DEFINE_RAW_SPINLOCK(census_lock);
static bool census_lost, census_active;

static void remember_file(struct inode *inode)
{
	u64 key = ((u64)inode->i_ino << 32) | inode->i_generation;
	unsigned int i, slot = hash_64(key, CENSUS_BITS);
	unsigned long irq;

	raw_spin_lock_irqsave(&census_lock, irq);
	if (unlikely(census_active || !inode->i_ino || inode->i_ino > U32_MAX))
		goto lost;
	for (i = 0; i < 64; i++) {
		if (!census_keys[slot] || census_keys[slot] == key) {
			census_keys[slot] = key;
			goto out;
		}
		slot = (slot + 1) & (ARRAY_SIZE(census_keys) - 1);
	}
lost:
	census_lost = true;
out:
	raw_spin_unlock_irqrestore(&census_lock, irq);
}

/* C.extra. EXCLUSIVE is an instantaneous guest-side filter only. It cannot
 * establish revocation, DMA quiescence, host page identity or immutability. */
enum census_flags {
	CF_DIRTY = BIT(0), CF_WRITEBACK = BIT(1), CF_BUSY = BIT(2),
	CF_UNMAPPED = BIT(3), CF_DELAY = BIT(4), CF_UNWRITTEN = BIT(5),
	CF_LARGE = BIT(6), CF_EXCLUSIVE = BIT(7), CF_VALID = BIT(8),
	CF_BH_DIRTY = BIT(9), CF_ALIAS = BIT(10), CF_REF = BIT(11),
	CF_RACE = BIT(12), CF_BH_BUSY = BIT(13),
};

static u32 census_buffer(struct folio *folio, struct super_block *sb, u64 *sector)
{
	struct buffer_head *bh = folio_buffers(folio);
	u32 flags = 0;

	if (!bh || bh->b_this_page != bh || bh->b_folio != folio ||
	    bh->b_size != PAGE_SIZE)
		return CF_UNMAPPED;
	if (buffer_dirty(bh))
		flags |= CF_BH_DIRTY;
	if (buffer_delay(bh))
		flags |= CF_DELAY;
	if (buffer_unwritten(bh))
		flags |= CF_UNWRITTEN;
	if (buffer_locked(bh) || buffer_async_write(bh) || buffer_async_read(bh) ||
	    buffer_write_io_error(bh) || !buffer_uptodate(bh) || atomic_read(&bh->b_count))
		flags |= CF_BH_BUSY;
	if (!buffer_mapped(bh) || bh->b_bdev != sb->s_bdev)
		return flags | CF_UNMAPPED;
	/* A delayed buffer may be marked mapped with a dummy block number. */
	if (!(flags & (CF_DELAY | CF_UNWRITTEN))) {
		if (!bh->b_blocknr || bh->b_blocknr >= sb_bdev_nr_blocks(sb))
			return flags | CF_UNMAPPED;
		*sector = bh->b_blocknr << (PAGE_SHIFT - SECTOR_SHIFT);
	}
	return flags;
}

static u32 census_folio(struct xa_state *xas, struct folio *folio,
			struct inode *inode, u64 *sector)
{
	u32 flags = 0;

	/* As in filemap_get_entry(), take a speculative reference and reload.
	 * Unlike a demand lookup, don't retry a migrating or evicted page. */
	if (!folio_try_get(folio))
		return CF_RACE;
	if (xas_reload(xas) != folio) {
		flags = CF_RACE;
		goto put;
	}
	if (!folio_trylock(folio)) {
		flags = CF_BUSY;
		goto put;
	}
	if (folio->mapping != &inode->i_data || folio->index != xas->xa_index) {
		flags = CF_RACE;
		goto unlock;
	}
	if (folio_test_dirty(folio))
		flags |= CF_DIRTY;
	if (folio_test_writeback(folio))
		flags |= CF_WRITEBACK;
	if (folio_order(folio))
		flags |= CF_LARGE;
	if (flags & (CF_WRITEBACK | CF_LARGE))
		goto unlock;
	if (folio_test_uptodate(folio))
		flags |= CF_VALID;
	if (folio_mapped(folio) || mapping_writably_mapped(&inode->i_data))
		flags |= CF_ALIAS;
	/* Cache, this lookup and (if attached) the private buffer ring. */
	if (folio_maybe_dma_pinned(folio) || folio_test_mlocked(folio) ||
	    folio_ref_count(folio) != 2 + !!folio_test_private(folio))
		flags |= CF_REF;
	if (!(flags & (CF_ALIAS | CF_REF)))
		flags |= CF_EXCLUSIVE;
	flags |= census_buffer(folio, inode->i_sb, sector);
unlock:
	folio_unlock(folio);
put:
	folio_put(folio);
	return flags;
}

static bool census_current(struct inode *inode, u64 key)
{
	return !(inode_state_read_once(inode) &
		 (I_NEW | I_CREATING | I_WILL_FREE | I_FREEING | I_CLEAR)) &&
		READ_ONCE(inode->i_generation) == (u32)key &&
		inode->i_mapping == &inode->i_data && relevant(inode);
}

/* Called under RCU. Use only the embedded mapping, never igrab/iput from
 * probe context. Require a trailing I for any C to count as observed. */
static bool census_inode(struct inode *inode, u64 key, unsigned int *visited, u64 deadline)
{
	XA_STATE(xas, &inode->i_data.i_pages, 0);
	struct folio *folio;
	u32 flags = 0;

	if (!census_current(inode, key))
		return true;
	if (mapping_mapped(&inode->i_data))
		flags |= BIT(0);
	if (mapping_writably_mapped(&inode->i_data))
		flags |= BIT(1);
	if (atomic_read(&inode->i_dio_count))
		flags |= BIT(2);
	if (i_blocksize(inode) != PAGE_SIZE || IS_ENCRYPTED(inode) ||
	    IS_VERITY(inode) || IS_DAX(inode))
		flags |= BIT(3);
	xas_for_each(&xas, folio, ULONG_MAX) {
		u64 sector = 0;
		u32 state;

		if (++*visited > CENSUS_ENTRIES ||
		    (!(*visited & 127) && ktime_get_ns() >= deadline))
			return false;
		/* Count retries and exceptional entries against the same bound.
		 * Shadows and IDAX sources are values, never struct folios. */
		if (xas_retry(&xas, folio) || xa_is_value(folio) || xa_is_internal(folio))
			continue;
		state = census_folio(&xas, folio, inode, &sector);
		append(event(inode, 'C', xas.xa_index, sector, state));
	}
	if (census_current(inode, key))
		append(event(inode, 'I', i_size_read(inode), READ_ONCE(inode->i_nlink), flags));
	return true;
}

static void census(struct super_block *sb)
{
	unsigned long irq;
	unsigned int i, visited = 0;
	u64 deadline = ktime_get_ns() + CENSUS_NS;
	bool complete = true;

	if (sb->s_dev != MKDEV(major_id, minor_id))
		return;
	raw_spin_lock_irqsave(&census_lock, irq);
	if (census_active) {
		census_lost = true;
		raw_spin_unlock_irqrestore(&census_lock, irq);
		return;
	}
	census_active = true;
	raw_spin_unlock_irqrestore(&census_lock, irq);

	/* Writers have drained. A concurrent insertion still marks the cut
	 * incomplete, without modifying the table being scanned. */
	complete = sb->s_magic == EXT4_SUPER_MAGIC && sb->s_bdev && PAGE_SIZE == 4096;
	for (i = 0; complete && i < ARRAY_SIZE(census_keys); i++) {
		u64 key = census_keys[i];
		struct inode *inode;

		if (!key)
			continue;
		if (ktime_get_ns() >= deadline) {
			complete = false;
			break;
		}
		rcu_read_lock();
		inode = find_inode_by_ino_rcu(sb, key >> 32);
		if (inode)
			complete = census_inode(inode, key, &visited, deadline);
		rcu_read_unlock();
	}
	memset(census_keys, 0, sizeof(census_keys));
	raw_spin_lock_irqsave(&census_lock, irq);
	complete = complete && !census_lost;
	census_lost = census_active = false;
	raw_spin_unlock_irqrestore(&census_lock, irq);
	if (!complete)
		append((struct record){ .kind = '!' });
}
