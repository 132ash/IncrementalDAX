/* Counts reflect eligible catalog spans in each source subsection. Dense
 * layouts retain linear coordinates; sparse spans use compact aliases. */
static void binding_density_init(struct native_binding *b)
{
    if (!compact_windows) return;
    b->density_first = b->base / SZ_2M;
    b->density_count = DIV_ROUND_UP_ULL(b->base + b->length, SZ_2M) - b->density_first;
    b->density = kcalloc(b->density_count, sizeof(*b->density), GFP_KERNEL);
    if (b->density) atomic64_add(ksize(b->density), &source_bytes);
}

static void binding_density_update(struct native_binding *b, u64 offset, u64 length, int direction)
{
    if (!b->density) return;
    while (length) {
        u64 part = min_t(u64, length, SZ_2M - (offset & (SZ_2M - 1)));
        unsigned long index = offset / SZ_2M - b->density_first;
        atomic_add(direction * (int)(part >> PAGE_SHIFT), &b->density[index]);
        offset += part;
        length -= part;
    }
}

static bool binding_dense(struct native_binding *b, u64 offset, u64 length)
{
    if (!b || !b->density) return false;
    while (length) {
        u64 part = min_t(u64, length, SZ_2M - (offset & (SZ_2M - 1)));
        unsigned long index = offset / SZ_2M - b->density_first;
        if (atomic_read(&b->density[index]) < SZ_2M / PAGE_SIZE / 2) return false;
        offset += part;
        length -= part;
    }
    return true;
}
