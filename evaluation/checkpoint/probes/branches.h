/* SPDX-License-Identifier: GPL-2.0-only */
/* Diagnostic guest only. Sample under the existing folio lock. Never retain
 * a pointer on return or include bytes beyond the valid end of a file. */
#include <crypto/sha2.h>

struct fingerprint {
	u64 eof;
	u32 valid, copied, links;
	u8 digest[SHA256_DIGEST_SIZE];
};

static void fingerprint(struct fingerprint *fp, struct inode *inode,
			struct folio *f, size_t len)
{
	if (!len || len > PAGE_SIZE || folio_order(f) || !folio_test_locked(f) ||
	    IS_ENCRYPTED(inode) || IS_VERITY(inode) || f->mapping != inode->i_mapping ||
	    mapping_writably_mapped(f->mapping) || folio_pos(f) + len > fp->eof)
		return;
	fp->valid = len;
	fp->links = READ_ONCE(inode->i_nlink);
	sha256(folio_address(f), len, fp->digest);
}

static void write_fingerprint(struct fingerprint *fp, struct address_space *m,
			      struct folio *f, u64 pos, u32 copied)
{
	size_t len;

	*fp = (struct fingerprint){ .copied = copied,
		.eof = max_t(u64, i_size_read(m->host), pos + copied) };
	if (!copied || f->index != pos >> PAGE_SHIFT || copied > PAGE_SIZE - offset_in_page(pos))
		return;
	len = min_t(u64, PAGE_SIZE, fp->eof - folio_pos(f));
	/* Before write_end a fresh folio may not yet be marked uptodate. */
	if (folio_test_uptodate(f) || (!offset_in_page(pos) && copied == len))
		fingerprint(fp, m->host, f, len);
}

/* Two tagged rows followed by exactly one w or b, published as one event.
 * Invalid samples have length zero and cannot supply a candidate. */
static void append_fingerprint(const struct fingerprint *fp, struct record row)
{
	struct record a = { .kind = '[' };
	struct record b = { .kind = ']', .offset = fp->eof, .length = fp->valid,
			    .inode = fp->links };
	unsigned long flags;
	u64 pos;

	memcpy(&a, fp->digest, 28);
	memcpy(&b.extra, fp->digest + 28, 4);
	raw_spin_lock_irqsave(&lock, flags);
	pos = ring->head;
	ring->rows[pos % COUNT] = a;
	ring->rows[(pos + 1) % COUNT] = b;
	ring->rows[(pos + 2) % COUNT] = row;
	smp_store_release(&ring->head, pos + 3);
	raw_spin_unlock_irqrestore(&lock, flags);
}
