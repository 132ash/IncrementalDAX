/* Compact aliases retain original immutable file coordinates in one aperture.
 * The ordered range tree stores one record per source span, never per page. */
static gint window_compare(gconstpointer left, gconstpointer right, gpointer unused)
{
    const NativeWindow *a = left, *b = right;
    return (a->offset > b->offset) - (a->offset < b->offset);
}

static gint window_search(gconstpointer key, gconstpointer request)
{
    const NativeWindow *w = key, *r = request;
    if (r->offset + r->length <= w->offset) return -1;
    if (r->offset >= w->offset + w->length) return 1;
    return 0;
}

static NativeWindow *window_at(IDaxState *s, uint64_t offset)
{
    NativeWindow key = { .offset = offset, .length = 1 };
    return s->windows ? g_tree_search(s->windows, window_search, &key) : NULL;
}

static bool window_range(IDaxState *s, uint64_t index, uint64_t generation,
                         uint64_t offset, uint64_t length)
{
    if (!s->compact_windows || !length || offset < s->capacity - IDAX_WINDOW_BYTES ||
        offset >= s->capacity || length > s->capacity - offset) return false;
    while (length) {
        NativeWindow *w = window_at(s, offset);
        uint64_t part;
        if (!w || w->index != index || w->generation != generation) return false;
        part = MIN(length, w->offset + w->length - offset);
        offset += part;
        length -= part;
    }
    return true;
}

static int window_prepare(IDaxState *s, const NativeWindow *r, bool alias)
{
    Binding *b;
    int ret;
    uint64_t start;
    if (r->index >= IDAX_MAX_BINDINGS) return EINVAL;
    b = &s->bindings[r->index];
    if (!b->ready || b->pool || b->writable || b->generation != r->generation ||
        !r->length || ((r->source | r->length) & 4095) || r->source < b->offset ||
        r->source - b->offset >= b->length || r->length > b->length - (r->source - b->offset))
        return ESTALE;
    start = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    ret = madvise(s->address + (alias ? r->offset : r->source), r->length, MADV_WILLNEED);
    s->readahead_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - start;
    s->readahead_bytes += r->length;
    if (ret) return errno;
    /* The first demand fault can establish exactly this request's remaining
     * EPT entries. The source registry retains the original coordinates. */
    if (!alias && s->source_adaptive && b->prefetch_registered)
        return -source_hint(s, r->index, r->generation, r->source, r->length, false);
    return 0;
}

typedef struct WindowPrepareSpan { uint64_t offset, length; } WindowPrepareSpan;

static gint window_prepare_compare(gconstpointer left, gconstpointer right)
{
    const WindowPrepareSpan *a = left, *b = right;
    return (a->offset > b->offset) - (a->offset < b->offset);
}

static int window_prepare_spans(IDaxState *s, uint64_t index, uint64_t generation,
        uint64_t offset, uint64_t length, uint64_t *bytes, uint64_t *calls)
{
    GArray *spans = g_array_new(false, false, sizeof(WindowPrepareSpan));
    uint64_t begin = 0, end = 0;
    int ret = 0;
    while (length) {
        NativeWindow *w = window_at(s, offset);
        WindowPrepareSpan span;
        if (!w || w->index != index || w->generation != generation) { ret = ESTALE; goto out; }
        span.length = MIN(length, w->offset + w->length - offset);
        span.offset = w->source + offset - w->offset;
        g_array_append_val(spans, span);
        offset += span.length;
        length -= span.length;
    }
    g_array_sort(spans, window_prepare_compare);
    for (guint n = 0; n <= spans->len; n++) {
        WindowPrepareSpan *span = n < spans->len ? &g_array_index(spans, WindowPrepareSpan, n) : NULL;
        if (span && end && span->offset <= end + (64 << 10)) {
            end = MAX(end, span->offset + span->length);
            continue;
        }
        if (end) {
            if (madvise(s->address + begin, end - begin, MADV_WILLNEED)) ret = errno;
            *bytes += end - begin;
            (*calls)++;
        }
        if (span) { begin = span->offset; end = begin + span->length; }
    }
out:
    g_array_free(spans, true);
    return ret;
}

static int window_install(IDaxState *s, const NativeWindow *request, bool restored)
{
    const NativeWindow *r = request;
    NativeWindow *w;
    Binding *b;
    void *address;
    if (!s->compact_windows || r->index >= IDAX_MAX_BINDINGS || !r->token ||
        !r->length || ((r->offset | r->length | r->source) & 4095) ||
        r->offset < s->capacity - IDAX_WINDOW_BYTES || r->offset >= s->capacity ||
        r->length > s->capacity - r->offset) return EINVAL;
    b = &s->bindings[r->index];
    if (!b->ready || b->pool || b->writable || b->generation != r->generation ||
        r->source < b->offset || r->source - b->offset >= b->length ||
        r->length > b->length - (r->source - b->offset)) return ESTALE;
    w = window_at(s, r->offset);
    if (w) {
        if (!memcmp(w, r, sizeof(*w))) return 0;
        return EEXIST;
    }
    if (g_tree_search(s->windows, window_search, r)) return EEXIST;
    if (!restored && b->refs == UINT64_MAX) return EOVERFLOW;
    address = mmap(s->address + r->offset, r->length, PROT_READ,
                   MAP_PRIVATE | MAP_FIXED, b->fd, b->file_offset + r->source - b->offset);
    if (address == MAP_FAILED) return errno;
    madvise(address, r->length, MADV_RANDOM);
    madvise(address, r->length, MADV_NOHUGEPAGE);
    w = g_new(NativeWindow, 1);
    *w = *r;
    g_tree_insert(s->windows, w, w);
    if (!restored) b->refs++;
    s->window_bytes += r->length;
    s->window_maps++;
    if (r->offset < s->window_high) s->window_reuses++;
    s->window_high = MAX(s->window_high, r->offset + r->length);
    if (!restored && s->retained_hints) {
        int ret = register_source(s, r->index);
        if (!ret) source_hint(s, r->index, r->generation, r->offset, r->length, true);
        else s->retained_hint_errors++;
    }
    if (!restored && r->length > 4096) {
        window_prepare(s, r, true);
        /* Source identity and retained bounds are already published. With
         * eager population disabled, the normal KVM fault path installs EPT
         * on demand; no readiness bit bypasses MMU notifier validation. */
        if (s->window_eager_prefault) window_prefault(s, r);
    }
    return 0;
}

static int window_remove(IDaxState *s, const NativeWindow *r)
{
    NativeWindow *w = window_at(s, r->offset);
    Binding *b;
    void *address;
    if (!w || memcmp(w, r, sizeof(*w))) return ESTALE;
    b = &s->bindings[w->index];
    if (!b->ready || b->generation != w->generation || !b->refs) return ESTALE;
    if (s->retained_hints) {
        int ret = kvm_idax_hint_update(w->index, w->generation,
            s->parent.io_regions[2].addr + w->offset, w->length, 7);
        if (ret) { s->retained_hint_errors++; return -ret; }
    }
    /* MAP_FIXED replaces the old VMA and drains KVM translations through
     * MMU notifiers before the guest receives permission to reuse a slot. */
    address = mmap(s->address + w->offset, w->length, PROT_READ,
                   MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0);
    if (address == MAP_FAILED) return errno;
    s->window_bytes -= w->length;
    s->window_unmaps++;
    b->refs--;
    g_tree_remove(s->windows, w);
    return 0;
}

typedef struct WindowRemember { IDaxState *s; Error **errp; } WindowRemember;

static gboolean window_remember_one(gpointer key, gpointer value, gpointer opaque)
{
    NativeWindow *w = value;
    WindowRemember *r = opaque;
    int ret = source_hint(r->s, w->index, w->generation, w->offset, w->length, true);
    if (ret) error_setg_errno(r->errp, -ret, "restore immutable window hint");
    return ret != 0;
}

static void windows_remember(IDaxState *s, Error **errp)
{
    WindowRemember r = { s, errp };
    if (s->retained_hints && s->windows)
        g_tree_foreach(s->windows, window_remember_one, &r);
}

static void window_command(IDaxState *s, uint64_t dma)
{
    uint64_t words[8];
    NativeWindow request;
    int ret = EINVAL;
    uint64_t started = 0, io_before = 0, pf_before = 0;
    struct rusage usage_before, usage_after;
    if (s->prefault_profile) {
        started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        io_before = s->readahead_ns;
        pf_before = s->window_prefault_ns;
        getrusage(RUSAGE_THREAD, &usage_before);
    }
    if ((dma & 7) || pci_dma_read(&s->parent, dma, words, sizeof(words))) return;
    for (unsigned n = 0; n < 8; n++) words[n] = le64_to_cpu(words[n]);
    request = (NativeWindow){ .offset = words[5], .length = words[4],
        .source = words[3], .index = words[1], .generation = words[2], .token = words[6] };
    if (s->compact_windows) {
        if (words[0] == IDAX_WINDOW_MAP) ret = window_install(s, &request, false);
        else if (words[0] == IDAX_WINDOW_UNMAP) ret = window_remove(s, &request);
    }
    if (words[0] == IDAX_WINDOW_PREPARE) ret = window_prepare(s, &request, false);
    words[7] = cpu_to_le64(ret);
    pci_dma_write(&s->parent, dma + 7 * sizeof(uint64_t), &words[7], sizeof(uint64_t));
    if (s->prefault_profile) {
        uint64_t elapsed = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
        getrusage(RUSAGE_THREAD, &usage_after);
        fprintf(stderr, "IDAX_WINDOW {\"start_ns\":%" PRIu64 ",\"ns\":%" PRIu64
                ",\"pid\":%d,\"tid\":%d,\"op\":%" PRIu64
                ",\"index\":%" PRIu64 ",\"generation\":%" PRIu64
                ",\"base\":%" PRIu64 ",\"source\":%" PRIu64
                ",\"offset\":%" PRIu64 ",\"length\":%" PRIu64
                ",\"token\":%" PRIu64 ",\"readahead_ns\":%" PRIu64
                ",\"prefault_ns\":%" PRIu64 ",\"major\":%ld,\"inblock\":%ld,\"error\":%d}\n",
                started, elapsed, getpid(), qemu_get_thread_id(), words[0],
                request.index, request.generation, s->parent.io_regions[2].addr,
                request.source, request.offset, request.length, request.token,
                s->readahead_ns - io_before, s->window_prefault_ns - pf_before,
                usage_after.ru_majflt - usage_before.ru_majflt,
                usage_after.ru_inblock - usage_before.ru_inblock, ret);
    }
}

static gboolean window_save_one(gpointer key, gpointer value, gpointer opaque)
{
    NativeWindow **cursor = opaque;
    *(*cursor)++ = *(NativeWindow *)value;
    return false;
}

static int windows_save(IDaxState *s)
{
    NativeWindow *cursor;
    s->saved_window_count = s->windows ? g_tree_nnodes(s->windows) : 0;
    s->saved_windows = g_new(NativeWindow, s->saved_window_count);
    cursor = s->saved_windows;
    if (s->windows) g_tree_foreach(s->windows, window_save_one, &cursor);
    return 0;
}

typedef struct WindowDrop { IDaxState *s; Error **errp; } WindowDrop;

static gboolean window_drop_one(gpointer key, gpointer value, gpointer opaque)
{
    NativeWindow *w = value;
    WindowDrop *drop = opaque;
    if (madvise(drop->s->address + w->offset, w->length, MADV_DONTNEED)) {
        error_setg_errno(drop->errp, errno, "drop compact source mapping");
        return true;
    }
    return false;
}

static void windows_drop(IDaxState *s, Error **errp)
{
    WindowDrop drop = { s, errp };
    if (s->windows) g_tree_foreach(s->windows, window_drop_one, &drop);
}

static int windows_save_done(void *opaque)
{
    IDaxState *s = opaque;
    g_clear_pointer(&s->saved_windows, g_free);
    s->saved_window_count = 0;
    return 0;
}

static bool windows_count_valid(void *opaque, int version)
{
    IDaxState *s = opaque;
    return s->saved_window_count >= 0 && s->saved_window_count <= IDAX_WINDOW_BYTES / 4096;
}

static int windows_load(IDaxState *s)
{
    int ret = 0;
    if (!windows_count_valid(s, 3)) return -EINVAL;
    for (int32_t n = 0; n < s->saved_window_count; n++) {
        ret = window_install(s, &s->saved_windows[n], true);
        if (ret) break;
    }
    windows_save_done(s);
    return -ret;
}

static const VMStateDescription native_window_state = {
    .name = "idax/native-window", .version_id = 1, .minimum_version_id = 1,
    .fields = (VMStateField[]) {
        VMSTATE_UINT64(offset, NativeWindow), VMSTATE_UINT64(length, NativeWindow),
        VMSTATE_UINT64(source, NativeWindow), VMSTATE_UINT64(index, NativeWindow),
        VMSTATE_UINT64(generation, NativeWindow), VMSTATE_UINT64(token, NativeWindow),
        VMSTATE_END_OF_LIST()
    }
};
