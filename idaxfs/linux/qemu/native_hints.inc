/* Migration carries the bounded host preparation history without fetching
 * source bytes. Restored coordinates are checked against the current source
 * identities and compact windows before any host hint is installed. */
#define NATIVE_HINT_LIMIT 4096

static bool hints_count_valid(void *opaque, int version)
{
    IDaxState *s = opaque;
    return s->saved_hint_count >= 0 && s->saved_hint_count <= NATIVE_HINT_LIMIT;
}

static bool hint_valid(IDaxState *s, const NativeHint *h)
{
    Binding *b;
    if (h->index >= IDAX_MAX_BINDINGS || !h->length ||
        ((h->offset | h->length) & 4095) || h->offset >= s->capacity ||
        h->length > s->capacity - h->offset) return false;
    b = &s->bindings[h->index];
    if (!b->ready || b->pool || b->writable || b->generation != h->generation)
        return false;
    return (h->offset >= b->offset && h->offset - b->offset < b->length &&
            h->length <= b->length - (h->offset - b->offset)) ||
        window_range(s, h->index, h->generation, h->offset, h->length);
}

static bool hints_valid(void *opaque, int version)
{
    IDaxState *s = opaque;
    if (!hints_count_valid(s, version)) return false;
    if (!s->saved_hints_enabled) return !s->saved_hint_count;
    if (!s->restore_hints || !s->retained_hints) return false;
    for (int32_t n = 0; n < s->saved_hint_count; n++)
        if (!hint_valid(s, &s->saved_hints[n])) return false;
    return true;
}

static void hints_save_done(IDaxState *s)
{
    g_clear_pointer(&s->saved_hints, g_free);
    s->saved_hint_count = 0;
    s->saved_hints_enabled = false;
}

static int hints_save(IDaxState *s)
{
    uint64_t (*rows)[4], base = s->parent.io_regions[2].addr;
    uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    int count;
    if (!s->restore_hints) return 0;
    if (!s->retained_hints || base == PCI_BAR_UNMAPPED) return -EINVAL;
    rows = g_malloc_n(NATIVE_HINT_LIMIT, sizeof(*rows));
    count = kvm_idax_hint_export(rows, NATIVE_HINT_LIMIT);
    if (count < 0) { g_free(rows); return count; }
    s->saved_hints = g_new(NativeHint, count);
    s->saved_hint_count = count;
    s->saved_hints_enabled = true;
    for (int n = 0; n < count; n++) {
        uint64_t first = rows[n][2] << 12, end = rows[n][3] << 12;
        if (first < base || end <= first) { g_free(rows); return -EINVAL; }
        s->saved_hints[n] = (NativeHint){ rows[n][0], rows[n][1], first - base, end - first };
    }
    g_free(rows);
    if (!hints_valid(s, 4)) return -EINVAL;
    s->hint_snapshot_ranges = count;
    s->hint_snapshot_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    return 0;
}

static void hints_restore(IDaxState *s, Error **errp)
{
    uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    if (!s->saved_hints_enabled) return;
    if (!hints_valid(s, 4)) {
        error_setg(errp, "invalid restored source hint coverage");
        return;
    }
    for (int32_t n = 0; n < s->saved_hint_count; n++) {
        NativeHint *h = &s->saved_hints[n];
        /* Keep the saved interval boundaries and oldest-first eviction
         * order for both linear coordinates and independent aliases. */
        int ret = source_hint(s, h->index, h->generation, h->offset, h->length, true);
        if (ret) {
            error_setg_errno(errp, -ret, "restore source hint %d", n);
            return;
        }
    }
    s->hint_restore_ranges = s->saved_hint_count;
    s->hint_restore_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    {
        int ret = hints_prefault(s);
        if (ret) {
            error_setg_errno(errp, -ret, "prepare recent small source ranges");
            return;
        }
    }
    s->hints_restored = true;
    hints_save_done(s);
}

static const VMStateDescription native_hint_state = {
    .name = "idax/native-hint", .version_id = 1, .minimum_version_id = 1,
    .fields = (VMStateField[]) {
        VMSTATE_UINT64(index, NativeHint), VMSTATE_UINT64(generation, NativeHint),
        VMSTATE_UINT64(offset, NativeHint), VMSTATE_UINT64(length, NativeHint),
        VMSTATE_END_OF_LIST()
    }
};
