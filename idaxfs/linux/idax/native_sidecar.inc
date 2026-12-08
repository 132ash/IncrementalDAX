/* One shared readonly mapping, no FS_DAX registration or per-inode preload. */
static bool sidecar = true;
module_param(sidecar, bool, 0444);
struct idax_sidecar_entry {
    __le64 ino;
    __le32 generation;
    __le16 source_slot, flags;
    __le64 source_off;
    __le32 len_pages, tail_bytes;
};
static_assert(sizeof(struct idax_sidecar_entry) == 32);

static u64 sidecar_hash(u64 ino, u32 generation)
{
    u64 x = ino ^ ((u64)generation << 32);
    x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
    x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
}

static bool sidecar_lookup(struct native_catalog *c, struct inode *inode,
        struct catalog_inode *ci, struct catalog_extent *extent)
{
    struct native_block_root *root = c->block;
    u64 start, size = i_size_read(inode);
    unsigned int probe;
    if (!sidecar || !root->sidecar_address || size < PAGE_SIZE || mapping_writably_mapped(inode->i_mapping) ||
        (ci && ci->generation == inode->i_generation && ci->dirty)) return false;
    c->sidecar_lookups++;
    start = sidecar_hash(inode->i_ino, inode->i_generation);
    for (probe = 0; probe < 4; probe++) {
        struct idax_sidecar_entry row;
        struct block_source *source;
        u64 pages, offset, length, exact;
        unsigned int slot, tail;
        memcpy_fromio(&row, root->sidecar_address + PAGE_SIZE +
            ((start + probe) & (root->sidecar_slots - 1)) * sizeof(row), sizeof(row));
        if (!row.ino) return false;
        if (le64_to_cpu(row.ino) != inode->i_ino ||
            le32_to_cpu(row.generation) != inode->i_generation) continue;
        pages = le32_to_cpu(row.len_pages); tail = le32_to_cpu(row.tail_bytes);
        slot = le16_to_cpu(row.source_slot); offset = le64_to_cpu(row.source_off);
        length = pages << PAGE_SHIFT;
        if (!pages || tail >= PAGE_SIZE || slot >= 256 ||
            le16_to_cpu(row.flags) != 1 || !PAGE_ALIGNED(offset)) return false;
        exact = tail ? length - PAGE_SIZE + tail : length;
        if (exact != size || test_bit(slot, root->unshared)) return false;
        source = &root->sources[0][slot];
        if (!source->binding || offset >= source->length || length > source->length - offset)
            return false;
        *extent = (struct catalog_extent){source->binding, 0, source->offset + offset, length};
        c->sidecar_hits++;
        return true;
    }
    return false;
}

static void sidecar_map(struct native_block_root *root, struct native_binding *b,
                        u64 offset, u64 length)
{
    void __iomem *address;
    u64 slots;
    if (!sidecar || length < 8192 || length > (64ULL << 20) + PAGE_SIZE) return;
    address = ioremap_cache(b->dev->physical + offset, length);
    if (!address) return;
    slots = readq(address + 8);
    if (readq(address) != 0x3130435358414449ULL || !is_power_of_2(slots) ||
        slots > (2 << 20) || PAGE_SIZE + slots * 32 != length ||
        readq(address + 16) != root->generation) {
        iounmap(address); return;
    }
    root->sidecar_address = address;
    root->sidecar_slots = slots;
}
