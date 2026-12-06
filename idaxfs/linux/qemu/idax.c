/* SPDX-License-Identifier: GPL-2.0-only */
/* Immutable files and sealable shared epochs in a fixed device aperture. */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qapi/qapi-commands-idax.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "hw/pci/msi.h"
#include "hw/qdev-properties.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "qemu/bswap.h"
#include "qemu/error-report.h"
#include "qemu/thread.h"
#include "sysemu/runstate.h"
#include "sysemu/kvm.h"
#include "monitor/monitor.h"
#include "migration/blocker.h"
#include "migration/vmstate.h"
#include "idax-protocol.h"
#include "sysemu/cpus.h"
#include "hw/core/cpu.h"
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <linux/kvm.h>

#ifndef KVM_PRE_FAULT_MEMORY
struct kvm_pre_fault_memory {
    uint64_t gpa, size, flags, padding[5];
};
#define KVM_PRE_FAULT_MEMORY _IOWR(KVMIO, 0xd5, struct kvm_pre_fault_memory)
#endif

typedef struct Binding {
    bool ready, prepared;
    bool pool, writable, ept_sealed;
    bool prefetch_registered, mapping_managed;
    MemoryRegion *region;
    void *staging;
    uint64_t generation, layer, offset, length, file_offset, refs;
    uint64_t device, inode;
    uint64_t collapse_previous_end, collapse_until;
    int fd, lease;
} Binding;

typedef struct NativeBindingState {
    bool ready;
    uint64_t generation, layer, offset, length, file_offset, refs, device, inode;
} NativeBindingState;

typedef struct NativeWindow {
    uint64_t offset, length, source, index, generation, token;
} NativeWindow;

typedef struct NativeHint {
    uint64_t index, generation, offset, length;
} NativeHint;

typedef struct IDaxState {
    PCIDevice parent;
    MemoryRegion control, data, backing;
    void *address;
    Binding bindings[IDAX_MAX_BINDINGS];
    uint64_t selected, generation, result, capacity;
    Error *migration_blocker;
    bool external_sources;
    uint64_t migration_capacity;
    NativeBindingState saved[IDAX_MAX_BINDINGS];
    bool compact_windows, prefault_profile;
    bool window_eager_prefault;
    bool retained_hints, retained_hints_checked;
    bool restore_hints, saved_hints_enabled, hints_restored;
    bool hint_prefault;
    uint64_t hint_prefault_limit;
    int32_t saved_hint_count;
    NativeHint *saved_hints;
    uint64_t hint_snapshot_ranges, hint_snapshot_ns, hint_restore_ranges, hint_restore_ns;
    uint64_t hint_prefault_ranges, hint_prefault_bytes, hint_prefault_ns, hint_prefault_calls;
    uint64_t retained_hint_errors;
    GTree *windows;
    uint64_t window_bytes, window_maps, window_unmaps, window_high, window_reuses;
    uint64_t window_prefault_bytes, window_prefault_ns, window_prefault_calls, window_prefault_errors;
    int32_t saved_window_count;
    NativeWindow *saved_windows;
    uint64_t mapping_inflight, mapping_peak, mapping_requests, mapping_bytes;
    uint64_t mapping_predictions, mapping_hint_requests, mapping_hint_bytes;
    uint64_t complete_mask;
    bool file_thp, source_adaptive;
    uint64_t source_dense_hint;
    uint64_t huge_bytes, huge_ns, huge_errors, huge_errno;
    uint64_t readahead_bytes, readahead_ns;
    int source_prefetch;
} IDaxState;

#define TYPE_IDAX "incremental-dax"
OBJECT_DECLARE_SIMPLE_TYPE(IDaxState, IDAX)

static void window_prefault(IDaxState *s, const NativeWindow *w);
static int register_source(IDaxState *s, uint64_t index);
static int source_hint(IDaxState *s, uint64_t index, uint64_t generation,
                       uint64_t offset, uint64_t length, bool alias);
static int hints_prefault(IDaxState *s);
#include "native_window.inc"
#include "native_hints.inc"

static IDaxState *device(Error **errp)
{
    Object *obj = object_resolve_path_type("", TYPE_IDAX, NULL);
    if (!obj) {
        error_setg(errp, "incremental-dax device is absent");
    }
    return obj ? IDAX(obj) : NULL;
}

static int register_source(IDaxState *s, uint64_t index)
{
    Binding *b = &s->bindings[index];
    int ret;
    if (!b->mapping_managed) {
        /* Host file readahead batches cold body I/O independently of EPT. */
        madvise(s->address + b->offset, b->length, s->source_adaptive ? MADV_RANDOM : MADV_NORMAL);
        /* file-thp enables demand allocation of read-only file THP.
         * No body is fetched until an actual fault or explicit preparation. */
        madvise(s->address + b->offset, b->length, s->file_thp && !s->source_adaptive ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
        b->mapping_managed = true;
    }
    /* Incoming migration binds identities before PCI BAR state is loaded.
     * The mapping policy applies immediately; KVM range registration follows
     * the restored BAR after RAM/device loading. */
    if (s->parent.io_regions[2].addr == PCI_BAR_UNMAPPED) return 0;
    if (b->prefetch_registered || s->source_prefetch < 0) return 0;
    if (s->retained_hints && !s->retained_hints_checked) {
        uint64_t values[8];
        ret = kvm_idax_hint_stats(values);
        if (ret) return ret;
        s->retained_hints_checked = true;
    }
    ret = kvm_idax_source(index, b->generation, s->parent.io_regions[2].addr + b->offset,
        b->length, false);
    if (ret == -ENOTTY) { s->source_prefetch = -1; return 0; }
    if (!ret) {
        s->source_prefetch = 1; b->prefetch_registered = true;
        if (s->source_adaptive) ret = kvm_idax_source_policy(index, b->generation, true);
        if (s->prefault_profile)
            fprintf(stderr, "IDAX_SOURCE {\"start_ns\":%" PRIu64
                    ",\"pid\":%d,\"index\":%" PRIu64 ",\"generation\":%" PRIu64
                    ",\"base\":%" PRIu64 ",\"offset\":%" PRIu64
                    ",\"length\":%" PRIu64 ",\"file_offset\":%" PRIu64 "}\n",
                    qemu_clock_get_ns(QEMU_CLOCK_REALTIME), getpid(), index,
                    b->generation, s->parent.io_regions[2].addr, b->offset,
                    b->length, b->file_offset);
    }
    return ret;
}

static int source_hint(IDaxState *s, uint64_t index, uint64_t generation,
                       uint64_t offset, uint64_t length, bool alias)
{
    uint64_t gpa = s->parent.io_regions[2].addr + offset;
    int ret;
    if (!s->retained_hints)
        return alias ? 0 : kvm_idax_source_hint(index, generation, gpa, length);
    ret = kvm_idax_hint_update(index, generation, gpa, length, alias ? 6 : 4);
    if (ret) s->retained_hint_errors++;
    return ret;
}

void qmp_x_idax_register_sources(Error **errp)
{
    IDaxState *s = device(errp);
    if (!s) return;
    if (s->parent.io_regions[2].addr == PCI_BAR_UNMAPPED) {
        error_setg(errp, "restore PCI BAR state before source registration");
        return;
    }
    for (unsigned int n = 0; n < IDAX_MAX_BINDINGS; n++) {
        Binding *b = &s->bindings[n];
        int ret;
        if (!b->ready || b->pool || b->writable) continue;
        ret = register_source(s, n);
        if (ret) {
            error_setg_errno(errp, -ret, "register restored source %u", n);
            return;
        }
    }
    windows_remember(s, errp);
    if (!*errp) hints_restore(s, errp);
}

/* Apply density policy without fetching source contents. Ranges are full,
 * trained windows in the same binding generation used by the catalog. */
void qmp_x_idax_source_policy(bool enabled, IdaxMapRangeList *ranges,
    bool has_dense_hint_bytes, uint64_t dense_hint_bytes, Error **errp)
{
    IDaxState *s = device(errp);
    IdaxMapRangeList *row;
    uint64_t dense_hint = has_dense_hint_bytes ? dense_hint_bytes : (256 << 10);
    if (!s) return;
    if (dense_hint < (64 << 10) || dense_hint > (2 << 20) ||
        (dense_hint & (dense_hint - 1))) {
        error_setg(errp, "density hint must be a power of two from 64 KiB to 2 MiB");
        return;
    }
    for (row = ranges; row; row = row->next) {
        IdaxMapRange *r = row->value;
        Binding *b;
        if (r->index >= IDAX_MAX_BINDINGS) goto invalid;
        b = &s->bindings[r->index];
        if (!b->ready || b->pool || b->writable || b->generation != r->generation ||
            !r->length || ((r->offset | r->length) & ((2 << 20) - 1)) ||
            r->offset < b->offset || r->offset - b->offset >= b->length ||
            r->length > b->length - (r->offset - b->offset)) goto invalid;
    }
    s->source_adaptive = enabled;
    s->source_dense_hint = dense_hint;
    for (unsigned int n = 0; n < IDAX_MAX_BINDINGS; n++) {
        Binding *b = &s->bindings[n];
        if (b->ready && !b->pool && !b->writable) {
            if (b->prefetch_registered) {
                int ret = kvm_idax_source_policy(n, b->generation, enabled);
                if (ret) { error_setg_errno(errp, -ret, "set bounded source preparation"); return; }
            }
            madvise(s->address + b->offset, b->length, enabled ? MADV_RANDOM : MADV_NORMAL);
            madvise(s->address + b->offset, b->length,
                s->file_thp && !enabled ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
        }
    }
    if (s->file_thp) for (row = ranges; row; row = row->next) {
        madvise(s->address + row->value->offset, row->value->length, MADV_NORMAL);
        madvise(s->address + row->value->offset, row->value->length, MADV_HUGEPAGE);
    }
    return;
invalid:
    error_setg(errp, "invalid immutable density-policy range");
}

typedef struct Prefault {
    struct kvm_pre_fault_memory range;
    uint64_t calls;
    int error;
    bool profile;
} Prefault;

typedef struct PrefaultPart {
    IdaxMapRangeList *ranges;
    uint64_t base, bytes, count, calls, elapsed, stopped;
    int error;
    bool profile;
    QemuEvent done;
} PrefaultPart;

static void prefault_cpu(CPUState *cpu, run_on_cpu_data data)
{
    Prefault *p = data.host_ptr;
    struct rusage before, after;
    uint64_t started = 0, gpa = p->range.gpa, length = p->range.size;
    if (p->profile) {
        getrusage(RUSAGE_THREAD, &before);
        started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    }
    while (p->range.size) {
        uint64_t remaining = p->range.size;
        int ret = ioctl(cpu->kvm_fd, KVM_PRE_FAULT_MEMORY, &p->range);
        if (ret < 0) ret = -errno;
        p->calls++;
        if (ret < 0 && ret != -EINTR) { p->error = -ret; break; }
        if (ret >= 0 && p->range.size == remaining) { p->error = EIO; break; }
    }
    if (p->profile) {
        uint64_t elapsed = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
        getrusage(RUSAGE_THREAD, &after);
        fprintf(stderr, "IDAX_PREFAULT {\"cpu\":%d,\"gpa\":%" PRIu64
                ",\"length\":%" PRIu64 ",\"ns\":%" PRIu64
                ",\"user_us\":%ld,\"system_us\":%ld,\"minor\":%ld,\"major\":%ld"
                ",\"calls\":%" PRIu64 ",\"error\":%d}\n",
                cpu->cpu_index, gpa, length, elapsed,
                (after.ru_utime.tv_sec - before.ru_utime.tv_sec) * 1000000L +
                after.ru_utime.tv_usec - before.ru_utime.tv_usec,
                (after.ru_stime.tv_sec - before.ru_stime.tv_sec) * 1000000L +
                after.ru_stime.tv_usec - before.ru_stime.tv_usec,
                after.ru_minflt - before.ru_minflt, after.ru_majflt - before.ru_majflt,
                p->calls, p->error);
    }
}

static void window_prefault(IDaxState *s, const NativeWindow *w)
{
    Binding *b = &s->bindings[w->index];
    Prefault p = { .range = { .gpa = s->parent.io_regions[2].addr + w->offset,
                              .size = w->length }, .profile = s->prefault_profile };
    uint64_t started;
    if (!current_cpu || w->length <= 4096) return;
    b->refs++;
    started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    /* The request contains confirmed guest coverage. Populate it in one
     * KVM range operation while the guest waits for the mapping command. */
    qemu_mutex_unlock_iothread();
    prefault_cpu(current_cpu, RUN_ON_CPU_HOST_PTR(&p));
    qemu_mutex_lock_iothread();
    s->window_prefault_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    s->window_prefault_bytes += w->length - p.range.size;
    s->window_prefault_calls += p.calls;
    s->window_prefault_errors += p.error != 0;
    b->refs--;
}

/* A paused VM already owns both vCPUs. Split only EPT population; source
 * policy and binding references stay with the original batch owner. */
static void prefault_part_cpu(CPUState *cpu, run_on_cpu_data data)
{
    PrefaultPart *part = data.host_ptr;
    IdaxMapRangeList *row;
    unsigned int n = 0;
    qemu_mutex_unlock_iothread();
    for (row = part->ranges; row; row = row->next, n++) {
        IdaxMapRange *r = row->value;
        Prefault p = { .range = { .gpa = part->base + r->offset, .size = r->length },
                      .profile = part->profile };
        uint64_t tick;
        if (!(n & 1)) continue;
        tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        prefault_cpu(cpu, RUN_ON_CPU_HOST_PTR(&p));
        part->elapsed += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
        part->bytes += r->length - p.range.size;
        part->calls += p.calls;
        if (p.error) {
            part->error = p.error;
            part->stopped = r->offset + r->length - p.range.size;
            break;
        }
        part->count++;
    }
    qemu_mutex_lock_iothread();
    qemu_event_set(&part->done);
}

#define SOURCE_ENTRY_SIZE 72
#define SOURCE_ENTRY_LIMIT 32768

typedef struct PrefaultSource {
    int fd;
    uint8_t *data;
    size_t size;
    uint32_t count;
} PrefaultSource;

static bool prefault_source_open(IDaxState *s, PrefaultSource *source, bool source_only, Error **errp)
{
    struct stat st;
    const int seals = F_SEAL_SEAL | F_SEAL_GROW | F_SEAL_SHRINK;
    int actual;
    actual = fcntl(source->fd, F_GET_SEALS);
    if (actual < 0 || (actual & seals) != seals ||
        fstat(source->fd, &st) || !S_ISREG(st.st_mode) || st.st_size < 16 ||
        st.st_size > 16 + SOURCE_ENTRY_LIMIT * SOURCE_ENTRY_SIZE) goto invalid;
    source->size = st.st_size;
    source->data = mmap(NULL, source->size, PROT_READ | PROT_WRITE,
                        MAP_SHARED, source->fd, 0);
    if (source->data == MAP_FAILED) {
        source->data = NULL;
        goto invalid;
    }
    source->count = ldl_le_p(source->data + 12);
    if (memcmp(source->data, "IDAXSRC1", 8) || ldl_le_p(source->data + 8) != 1 ||
        source->count > SOURCE_ENTRY_LIMIT ||
        source->size != 16 + source->count * SOURCE_ENTRY_SIZE) goto invalid;
    for (uint32_t n = 0; n < source->count; n++) {
        uint8_t *entry = source->data + 16 + n * SOURCE_ENTRY_SIZE;
        uint64_t kind = ldq_le_p(entry), index = ldq_le_p(entry + 8);
        uint64_t offset = ldq_le_p(entry + 24), length = ldq_le_p(entry + 32);
        Binding *b;
        if ((kind != 1 && kind != 2 && kind != 3) || index >= IDAX_MAX_BINDINGS) goto invalid;
        b = &s->bindings[index];
        if (!b->ready || b->pool || b->writable ||
            b->generation != ldq_le_p(entry + 16) ||
            b->device != ldq_le_p(entry + 40) || b->inode != ldq_le_p(entry + 48) ||
            !length || ((offset | length) & 4095) || ldq_le_p(entry + 64) > 1) goto invalid;
        if (kind == 3) {
            if (ldq_le_p(entry + 56) || !s->compact_windows ||
                offset < s->capacity - IDAX_WINDOW_BYTES || offset >= s->capacity ||
                length > s->capacity - offset ||
                (!source_only && !window_range(s, index, b->generation, offset, length))) goto invalid;
        } else if (offset < b->offset || offset - b->offset >= b->length ||
                   length > b->length - (offset - b->offset) ||
                   b->file_offset + offset - b->offset != ldq_le_p(entry + 56)) goto invalid;
        if (kind == 2 && (length != (2 << 20) || (offset & ((2 << 20) - 1)))) goto invalid;
        if (n) {
            uint8_t *previous = entry - SOURCE_ENTRY_SIZE;
            bool greater = false;
            for (int k = 0; k < 5; k++) {
                uint64_t a = ldq_le_p(previous + k * 8), v = ldq_le_p(entry + k * 8);
                if (v > a) { greater = true; break; }
                if (v < a) goto invalid;
            }
            if (!greater) goto invalid;
        }
    }
    return true;
invalid:
    error_setg(errp, "invalid restore-group source identity, range or state");
    return false;
}

static uint8_t *prefault_source_entry(PrefaultSource *source, uint64_t kind,
                                    uint64_t index, uint64_t generation,
                                    uint64_t offset, uint64_t length)
{
    uint64_t key[] = { kind, index, generation, offset, length };
    uint32_t low = 0, high;
    if (!source) return NULL;
    high = source->count;
    while (low < high) {
        uint32_t middle = low + (high - low) / 2;
        uint8_t *entry = source->data + 16 + middle * SOURCE_ENTRY_SIZE;
        int comparison = 0;
        for (int k = 0; k < 5; k++) {
            uint64_t v = ldq_le_p(entry + k * 8);
            if (v != key[k]) { comparison = v < key[k] ? -1 : 1; break; }
        }
        if (!comparison) return entry + 64;
        if (comparison < 0) low = middle + 1;
        else high = middle;
    }
    return NULL;
}

static int prefault_source_lock(PrefaultSource *source, short type)
{
    struct flock lock = { .l_type = type, .l_whence = SEEK_SET };
    int ret;
    /* POSIX record locks distinguish QEMU processes even when SCM_RIGHTS
     * gives them descriptors for the same open file description. */
    do { ret = fcntl(source->fd, F_SETLKW, &lock); } while (ret < 0 && errno == EINTR);
    return ret < 0 ? errno : 0;
}

typedef struct PrefaultBatch {
    IDaxState *s;
    IdaxMapRangeList *ranges;
    IdaxMapResult *result;
    PrefaultSource *source;
    bool source_only, parallel;
    uint64_t base, stopped, submitted, completed;
    int error;
} PrefaultBatch;

static void prepare_file_huge(IDaxState *s, uint64_t index, uint64_t offset,
                              uint64_t length, IdaxMapResult *metrics,
                              PrefaultSource *source, bool all_reads)
{
    Binding *b = &s->bindings[index];
    uintptr_t start, end;
    uint64_t started, elapsed;
    if (s->compact_windows && offset >= s->capacity - IDAX_WINDOW_BYTES) {
        uint8_t *done = prefault_source_entry(source, 3, index, b->generation, offset, length);
        uint64_t bytes = 0, calls = 0;
        int ret;
        if (done && ldq_le_p(done)) {
            if (metrics) metrics->reused_readahead_calls++;
            return;
        }
        started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        ret = window_prepare_spans(s, index, b->generation, offset, length, &bytes, &calls);
        elapsed = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
        if (!ret && done) stq_le_p(done, 1);
        s->readahead_bytes += bytes;
        s->readahead_ns += elapsed;
        if (metrics) {
            metrics->readahead_calls += calls;
            metrics->readahead_bytes += bytes;
            metrics->readahead_ns += elapsed;
            metrics->readahead_errors += ret != 0;
        }
        return;
    }
    if (all_reads || length >= (64 << 10)) {
        int ret;
        uint8_t *done = prefault_source_entry(source, 1, index, b->generation, offset, length);
        if (done && ldq_le_p(done)) {
            metrics->reused_readahead_calls++;
            goto huge;
        }
        started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        ret = madvise(s->address + offset, length, MADV_WILLNEED);
        elapsed = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
        s->readahead_bytes += length;
        s->readahead_ns += elapsed;
        if (!ret && done) stq_le_p(done, 1);
        if (metrics) {
            metrics->readahead_calls++;
            metrics->readahead_bytes += length;
            metrics->readahead_ns += elapsed;
            metrics->readahead_errors += ret != 0;
        }
    }
huge:
    if (!s->file_thp || length < (256 << 10)) return;
    start = MAX(QEMU_ALIGN_DOWN((uintptr_t)s->address + offset, 2 << 20),
        QEMU_ALIGN_UP((uintptr_t)s->address + b->offset, 2 << 20));
    end = MIN(QEMU_ALIGN_UP((uintptr_t)s->address + offset + length, 2 << 20),
        QEMU_ALIGN_DOWN((uintptr_t)s->address + b->offset + b->length, 2 << 20));
    if (s->source_adaptive) {
        start = MAX(start, QEMU_ALIGN_UP((uintptr_t)s->address + offset, 2 << 20));
        end = MIN(end, QEMU_ALIGN_DOWN((uintptr_t)s->address + offset + length, 2 << 20));
    }
    /* Adjacent unaligned windows overlap one whole file-THP interval.
     * Reuse only that immediately preceding successful collapse. This is a
     * locality hint; page-cache/EPT validity remains with KVM and the MM. */
    if (offset == b->collapse_previous_end)
        start = MAX(start, b->collapse_until);
    b->collapse_previous_end = offset + length;
    b->collapse_until = start;
    started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    for (; start < end; start += 2 << 20) {
        uint8_t *done = prefault_source_entry(source, 2, index, b->generation,
            start - (uintptr_t)s->address, 2 << 20);
        uint64_t tick = metrics ? qemu_clock_get_ns(QEMU_CLOCK_REALTIME) : 0;
        int ret = madvise((void *)start, 2 << 20, MADV_HUGEPAGE);
        if (metrics) {
            metrics->huge_advice_calls++;
            metrics->huge_advice_errors += ret != 0;
            metrics->huge_advice_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
            tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        }
        if (done && ldq_le_p(done)) {
            metrics->reused_collapse_calls++;
            b->collapse_until = start + (2 << 20);
            continue;
        }
        ret = madvise((void *)start, 2 << 20, 25 /* MADV_COLLAPSE */);
        if (ret) { s->huge_errors++; s->huge_errno = errno; }
        else {
            s->huge_bytes += 2 << 20;
            b->collapse_until = start + (2 << 20);
            if (done) stq_le_p(done, 1);
        }
        if (metrics) {
            metrics->collapse_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
            metrics->collapse_calls++;
            metrics->collapse_errors += ret != 0;
            metrics->collapse_bytes += ret ? 0 : 2 << 20;
        }
    }
    s->huge_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
}

static void prefault_batch_cpu(CPUState *cpu, run_on_cpu_data data)
{
    PrefaultBatch *batch = data.host_ptr;
    IdaxMapRangeList *row;
    uint64_t entered = qemu_clock_get_ns(QEMU_CLOCK_REALTIME), tick;
    PrefaultPart part = { .ranges = batch->ranges, .base = batch->base,
                         .profile = batch->s->prefault_profile };
    unsigned int position = 0;
    bool split = false;
    batch->result->schedule_ns = entered - batch->submitted;
    /* References were acquired under BQL. File collapse and KVM population
     * can run alongside guest cache/PTE handoff on another vCPU. */
    qemu_mutex_unlock_iothread();
    if (batch->source) {
        tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        batch->error = prefault_source_lock(batch->source, F_WRLCK);
        batch->result->source_wait_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
        if (batch->error) goto complete;
        for (row = batch->ranges; row; row = row->next) {
            IdaxMapRange *r = row->value;
            tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
            prepare_file_huge(batch->s, r->index, r->offset, r->length,
                              batch->result, batch->source, true);
            batch->result->prepare_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
        }
        batch->error = prefault_source_lock(batch->source, F_UNLCK);
        if (batch->error) goto complete;
    }
    if (!batch->source) {
        /* Standalone handoff prepares the same immutable backing even when
         * parent EPT population is deferred. Issue bounded reads before any
         * KVM work; binding references cover both source-only and full mode. */
        for (row = batch->ranges; row; row = row->next) {
            IdaxMapRange *r = row->value;
            tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
            prepare_file_huge(batch->s, r->index, r->offset, r->length,
                              batch->result, NULL, true);
            batch->result->prepare_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
        }
    }
    if (batch->parallel) {
        qemu_event_init(&part.done, false);
        async_run_on_cpu(first_cpu, prefault_part_cpu, RUN_ON_CPU_HOST_PTR(&part));
        split = true;
    }
    for (row = batch->ranges; row; row = row->next, position++) {
        IdaxMapRange *r = row->value;
        Prefault p = { .range = { .gpa = batch->base + r->offset, .size = r->length },
                      .profile = batch->s->prefault_profile };
        if (split && (position & 1)) continue;
        if (batch->source_only) {
            batch->result->bytes += r->length;
            batch->result->ranges++;
            continue;
        }
        tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        prefault_cpu(cpu, RUN_ON_CPU_HOST_PTR(&p));
        batch->result->kvm_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
        batch->result->bytes += r->length - p.range.size;
        batch->result->calls += p.calls;
        if (p.error) {
            batch->error = p.error;
            batch->stopped = r->offset + r->length - p.range.size;
            break;
        }
        batch->result->ranges++;
    }
complete:
    if (split) {
        qemu_event_wait(&part.done);
        qemu_event_destroy(&part.done);
        batch->result->bytes += part.bytes;
        batch->result->ranges += part.count;
        batch->result->calls += part.calls;
        batch->result->kvm_ns += part.elapsed;
        if (!batch->error && part.error) {
            batch->error = part.error;
            batch->stopped = part.stopped;
        }
    }
    tick = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    qemu_mutex_lock_iothread();
    batch->result->bql_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - tick;
    for (row = batch->ranges; row; row = row->next)
        batch->s->bindings[row->value->index].refs--;
    batch->completed = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    batch->result->worker_ns = batch->completed - entered;
}

typedef struct RuntimeMap {
    IDaxState *s;
    uint64_t dma, words[IDAX_MAP_WORDS];
} RuntimeMap;

static void runtime_complete(IDaxState *s, unsigned int slot)
{
    if (msi_enabled(&s->parent)) {
        msi_notify(&s->parent, 0);
    } else {
        s->complete_mask |= 1ULL << slot;
        pci_set_irq(&s->parent, 1);
    }
}

static void runtime_map_cpu(CPUState *cpu, run_on_cpu_data data)
{
    RuntimeMap *request = data.host_ptr;
    IDaxState *s = request->s;
    Binding *b = &s->bindings[request->words[0]];
    Prefault p = { .range = { .gpa = s->parent.io_regions[2].addr + request->words[2],
                              .size = request->words[3] } };
    p.error = -register_source(s, request->words[0]);
    if (!p.error) {
        qemu_mutex_unlock_iothread();
        prepare_file_huge(s, request->words[0], request->words[2], request->words[3], NULL, NULL, false);
        prefault_cpu(cpu, RUN_ON_CPU_HOST_PTR(&p));
        qemu_mutex_lock_iothread();
    }
    request->words[4] = request->words[3] - p.range.size;
    request->words[5] = p.error;
    s->mapping_bytes += request->words[4];
    s->mapping_inflight -= request->words[3];
    b->refs--;
    /* Publish completion after the entire requested EPT interval. */
    pci_dma_write(&s->parent, request->dma + 4 * 8, &request->words[4], 2 * 8);
    request->words[7] = request->words[6];
    pci_dma_write(&s->parent, request->dma + 7 * 8, &request->words[7], 8);
    runtime_complete(s, request->words[6] & 1);
    g_free(request);
}

static CPUState *mapping_cpu(void)
{
    CPUState *cpu = qemu_get_cpu(1);
    return cpu ? cpu : first_cpu;
}

typedef struct HintPrefault {
    IDaxState *s;
    NativeHint *ranges;
    unsigned int count;
    int error;
} HintPrefault;

static void hints_prefault_cpu(CPUState *cpu, run_on_cpu_data data)
{
    HintPrefault *batch = data.host_ptr;
    IDaxState *s = batch->s;
    uint64_t base = s->parent.io_regions[2].addr;
    qemu_mutex_unlock_iothread();
    for (unsigned int n = 0; n < batch->count; n++) {
        NativeHint *h = &batch->ranges[n];
        Prefault p = { .range = { .gpa = base + h->offset, .size = h->length } };
        prefault_cpu(cpu, RUN_ON_CPU_HOST_PTR(&p));
        s->hint_prefault_bytes += h->length - p.range.size;
        s->hint_prefault_calls += p.calls;
        if (p.error) { batch->error = -p.error; break; }
        s->hint_prefault_ranges++;
    }
    qemu_mutex_lock_iothread();
}

static int hints_prefault(IDaxState *s)
{
    /* Recent small requests retain exact coordinates. Larger streams use
     * the existing hot-range path; this budget covers short source reads. */
    uint64_t remaining = s->hint_prefault_limit, started;
    HintPrefault batch = { .s = s };
    if (!s->hint_prefault || !s->saved_hint_count) return 0;
    if (runstate_is_running()) return -EBUSY;
    started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    batch.ranges = g_new(NativeHint, MIN(s->saved_hint_count, remaining / 4096));
    for (int32_t n = s->saved_hint_count - 1; n >= 0 && remaining; n--) {
        NativeHint h = s->saved_hints[n];
        if (h.offset >= s->capacity - IDAX_WINDOW_BYTES || h.length > (128ULL << 10)) continue;
        h.length = MIN(h.length, remaining);
        batch.ranges[batch.count++] = h;
        s->bindings[h.index].refs++;
        remaining -= h.length;
    }
    if (batch.count) run_on_cpu(mapping_cpu(), hints_prefault_cpu, RUN_ON_CPU_HOST_PTR(&batch));
    for (unsigned int n = 0; n < batch.count; n++) s->bindings[batch.ranges[n].index].refs--;
    g_free(batch.ranges);
    s->hint_prefault_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    return batch.error;
}

static void runtime_map(IDaxState *s, uint64_t dma)
{
    RuntimeMap *r = g_new0(RuntimeMap, 1);
    Binding *b;
    bool synchronous = false, bounded = false;
    r->s = s;
    r->dma = dma;
    if (pci_dma_read(&s->parent, dma, r->words, sizeof(r->words)) != MEMTX_OK) {
        g_free(r);
        return;
    }
    if (r->words[0] >= IDAX_MAX_BINDINGS || r->words[5] > IDAX_MAP_HINT_BOUNDED_SYNC) goto invalid;
    synchronous = r->words[5] == IDAX_MAP_HINT_SYNC ||
                  r->words[5] == IDAX_MAP_HINT_BOUNDED_SYNC;
    bounded = r->words[5] == IDAX_MAP_HINT_BOUNDED ||
              r->words[5] == IDAX_MAP_HINT_BOUNDED_SYNC;
    b = &s->bindings[r->words[0]];
    if (!b->ready || b->pool || b->writable || b->generation != r->words[1] ||
        !r->words[3] || r->words[3] > (r->words[5] ? (8 << 20) : (2 << 20)) ||
        ((r->words[2] | r->words[3]) & 4095) || r->words[2] < b->offset ||
        r->words[2] - b->offset >= b->length ||
        r->words[3] > b->length - (r->words[2] - b->offset) ||
        s->mapping_inflight + r->words[3] > IDAX_MAP_BUDGET) goto invalid;
    uint64_t extent_begin = r->words[2], extent_end = r->words[2] + r->words[3];
    if (bounded && r->words[4]) {
        extent_begin = (r->words[4] & UINT32_MAX) << 12;
        extent_end = (r->words[4] >> 32) << 12;
        if (extent_begin > r->words[2] || extent_end < r->words[2] + r->words[3] ||
            extent_begin < b->offset || extent_end > b->offset + b->length) goto invalid;
    }
    b->refs++;
    s->mapping_requests++;
    if (r->words[5]) {
        bool policy_huge = false, policy_interior = false;
        /* Publish policy and begin body I/O before returning to the demand
         * fault. Synchronous hints acknowledge this work without an IRQ. */
        if (s->file_thp) {
            uint64_t start = MAX(QEMU_ALIGN_DOWN(r->words[2], 2 << 20), b->offset);
            uint64_t end = MIN(QEMU_ALIGN_UP(r->words[2] + r->words[3], 2 << 20), b->offset + b->length);
            if (s->source_adaptive && bounded) {
                uint64_t bounded_start = MAX(start, QEMU_ALIGN_UP(extent_begin, 2 << 20));
                uint64_t bounded_end = MIN(end, QEMU_ALIGN_DOWN(extent_end, 2 << 20));
                policy_interior = bounded_start != start || bounded_end != end;
                start = bounded_start; end = bounded_end;
            }
            if (start < end && (!s->source_adaptive || r->words[3] >= s->source_dense_hint)) {
                if (madvise(s->address + start, end - start, MADV_HUGEPAGE)) {
                    b->refs--; goto invalid;
                }
                if (s->source_adaptive) madvise(s->address + start, end - start, MADV_NORMAL);
                policy_huge = true;
            }
            if (s->source_adaptive && !policy_huge) {
                uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
                madvise(s->address + r->words[2], r->words[3], MADV_WILLNEED);
                s->readahead_bytes += r->words[3];
                s->readahead_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
            }
        }
        s->mapping_hint_requests++;
        s->mapping_hint_bytes += r->words[3];
        if (s->source_adaptive && source_hint(s, r->words[0], b->generation,
                r->words[2], r->words[3], false)) {
            b->refs--; goto invalid;
        }
        r->words[4] = policy_huge ? IDAX_MAP_POLICY_HUGE |
            (policy_interior ? IDAX_MAP_POLICY_INTERIOR : 0) : 0;
        r->words[5] = 0; r->words[7] = r->words[6];
        pci_dma_write(&s->parent, dma + 4 * 8, &r->words[4], 4 * 8);
        b->refs--;
        if (!synchronous) runtime_complete(s, r->words[6] & 1);
        g_free(r); return;
    }
    s->mapping_predictions += r->words[6] & 1;
    s->mapping_inflight += r->words[3];
    s->mapping_peak = MAX(s->mapping_peak, s->mapping_inflight);
    async_run_on_cpu(mapping_cpu(), runtime_map_cpu, RUN_ON_CPU_HOST_PTR(r));
    return;
invalid:
    r->words[5] = EINVAL;
    r->words[7] = r->words[6];
    pci_dma_write(&s->parent, dma + 4 * 8, &r->words[4], 4 * 8);
    if (!synchronous) runtime_complete(s, r->words[6] & 1);
    g_free(r);
}

static void mapping_barrier(CPUState *cpu, run_on_cpu_data data) { }

IdaxWindowPolicy *qmp_x_idax_window_policy(bool eager, Error **errp)
{
    IDaxState *s = device(errp);
    IdaxWindowPolicy *previous;
    if (!s) return NULL;
    /* QMP and window installation serialize on BQL. This changes only future
     * installations; existing aliases and their invalidation are unchanged. */
    previous = g_new0(IdaxWindowPolicy, 1);
    previous->eager = s->window_eager_prefault;
    s->window_eager_prefault = eager;
    return previous;
}

IdaxMappingStats *qmp_x_idax_query_mapping(Error **errp)
{
    IDaxState *s = device(errp);
    IdaxMappingStats *r;
    uint64_t hints[8] = {};
    if (!s) return NULL;
    run_on_cpu(mapping_cpu(), mapping_barrier, RUN_ON_CPU_HOST_PTR(NULL));
    if (s->retained_hints) {
        int ret = kvm_idax_hint_stats(hints);
        if (ret) { error_setg_errno(errp, -ret, "query retained source hints"); return NULL; }
    }
    r = g_new0(IdaxMappingStats, 1);
    *r = (IdaxMappingStats) { .requests = s->mapping_requests, .bytes = s->mapping_bytes,
        .predictions = s->mapping_predictions, .hint_requests = s->mapping_hint_requests,
        .hint_bytes = s->mapping_hint_bytes, .inflight = s->mapping_inflight,
        .peak = s->mapping_peak, .huge_bytes = s->huge_bytes, .huge_ns = s->huge_ns,
        .huge_errors = s->huge_errors, .huge_errno = s->huge_errno, .file_thp = s->file_thp,
        .source_prefetch = s->source_prefetch > 0, .readahead_bytes = s->readahead_bytes,
        .readahead_ns = s->readahead_ns,
        .window_maps = s->window_maps, .window_unmaps = s->window_unmaps,
        .window_bytes = s->window_bytes, .window_count = s->windows ? g_tree_nnodes(s->windows) : 0,
        .window_reuses = s->window_reuses,
        .window_prefault_bytes = s->window_prefault_bytes,
        .window_prefault_ns = s->window_prefault_ns,
        .window_prefault_calls = s->window_prefault_calls,
        .window_prefault_errors = s->window_prefault_errors,
        .retained_hints = s->retained_hints, .hint_range_peak = hints[0],
        .hints_restored = s->hints_restored,
        .hint_snapshot_ranges = s->hint_snapshot_ranges, .hint_snapshot_ns = s->hint_snapshot_ns,
        .hint_restore_ranges = s->hint_restore_ranges, .hint_restore_ns = s->hint_restore_ns,
        .hint_prefault_ranges = s->hint_prefault_ranges, .hint_prefault_bytes = s->hint_prefault_bytes,
        .hint_prefault_ns = s->hint_prefault_ns, .hint_prefault_calls = s->hint_prefault_calls,
        .hint_evictions = hints[1], .hint_metadata_bytes = hints[2],
        .hint_ranges = hints[3], .hint_refault_hits = hints[4],
        .hint_errors = s->retained_hint_errors,
        .hint_readahead_calls = hints[5], .hint_readahead_bytes = hints[6],
        .hint_readahead_errors = hints[7] };
    return r;
}

void qmp_x_idax_reset_hints(Error **errp)
{
    IDaxState *s = device(errp);
    int ret;
    if (!s || !s->retained_hints) return;
    ret = kvm_idax_hint_update(0, 0, 0, 0, 8);
    if (ret) error_setg_errno(errp, -ret, "clear retained source hints");
}

void qmp_x_idax_drop_mappings(Error **errp)
{
    IDaxState *s = device(errp);
    if (!s) return;
    run_on_cpu(mapping_cpu(), mapping_barrier, RUN_ON_CPU_HOST_PTR(NULL));
    for (unsigned int n = 0; n < IDAX_MAX_BINDINGS; n++) {
        Binding *b = &s->bindings[n];
        if (!b->ready || b->pool || b->writable) continue;
        /* File cache survives; MMU notifiers revoke only this host mapping. */
        if (madvise(s->address + b->offset, b->length, MADV_DONTNEED)) {
            error_setg_errno(errp, errno, "drop immutable mapping");
            return;
        }
    }
    windows_drop(s, errp);
}

static IdaxMapResult *idax_prefault(IdaxMapRangeList *ranges, PrefaultSource *source,
                                  bool source_only, Error **errp)
{
    IDaxState *s = device(errp);
    IdaxMapRangeList *row;
    IdaxMapResult *result;
    uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    uint64_t bytes = 0;
    unsigned int count = 0;
    if (!s) return NULL;
    /* Validate the complete batch before performing any preparation. */
    for (row = ranges; row; row = row->next) {
        IdaxMapRange *r = row->value;
        Binding *b;
        if (r->index >= IDAX_MAX_BINDINGS) goto invalid;
        b = &s->bindings[r->index];
        if (!b->ready || b->pool || b->writable || b->generation != r->generation ||
            !r->length || ((r->offset | r->length) & 4095) ||
            ((r->offset < b->offset || r->offset - b->offset >= b->length ||
            r->length > b->length - (r->offset - b->offset)) &&
            (source_only || !window_range(s, r->index, r->generation, r->offset, r->length)))) goto invalid;
        if (register_source(s, r->index)) goto invalid;
        if (r->length > UINT64_MAX - bytes) goto invalid;
        bytes += r->length;
        count++;
    }
    if (s->retained_hints && !source_only) {
        for (row = ranges; row; row = row->next) {
            IdaxMapRange *r = row->value;
            if (source_hint(s, r->index, r->generation, r->offset, r->length,
                            r->offset >= s->capacity - IDAX_WINDOW_BYTES)) goto invalid;
        }
    }
    result = g_new0(IdaxMapResult, 1);
    {
        PrefaultBatch batch = { .s = s, .ranges = ranges, .result = result, .source = source,
            .source_only = source_only,
            .parallel = !source_only && source && count > 1 &&
                        (count >= 256 || bytes >= (16 << 20)) &&
                        !runstate_is_running() && mapping_cpu() != first_cpu,
            .base = s->parent.io_regions[2].addr };
        for (row = ranges; row; row = row->next)
            s->bindings[row->value->index].refs++;
        batch.submitted = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        result->validate_ns = batch.submitted - started;
        run_on_cpu(mapping_cpu(), prefault_batch_cpu, RUN_ON_CPU_HOST_PTR(&batch));
        result->finish_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - batch.completed;
        if (batch.error) {
            error_setg_errno(errp, batch.error, "IDAX prefault stopped at aperture offset 0x%" PRIx64,
                batch.stopped);
            g_free(result);
            return NULL;
        }
    }
    result->elapsed_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    result->source_state_bytes = source ? source->size : 0;
    return result;
invalid:
    error_setg(errp, "invalid immutable prefault range or generation");
    return NULL;
}

IdaxMapResult *qmp_x_idax_prefault(IdaxMapRangeList *ranges, Error **errp)
{
    return idax_prefault(ranges, NULL, false, errp);
}

IdaxMapResult *qmp_x_idax_prefault_data(const char *fdname,
                                      const char *source_fdname,
                                      bool has_source_only, bool source_only, Error **errp)
{
    const size_t maximum = 16 + 32768 * 32;
    const int required_seals = F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK;
    uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    int fd = monitor_get_fd(monitor_cur(), fdname, errp);
    struct stat st;
    uint8_t *data = NULL;
    IdaxMapRange *values = NULL;
    IdaxMapRangeList *rows = NULL;
    IdaxMapResult *result = NULL;
    uint32_t count;
    size_t done = 0;
    int seals;
    PrefaultSource source = { .fd = -1 };
    if (fd < 0) return NULL;
    if (source_fdname) {
        source.fd = monitor_get_fd(monitor_cur(), source_fdname, errp);
        if (source.fd < 0) goto out;
    }
    /* A checkpoint may warm immutable backing without creating parent EPT
     * entries. Restore-group state is optional deduplication, not authority:
     * idax_prefault validates every binding, generation and source range. */
    seals = fcntl(fd, F_GET_SEALS);
    if (seals < 0 || (seals & required_seals) != required_seals ||
        fstat(fd, &st) || !S_ISREG(st.st_mode) ||
        st.st_size < 48 || st.st_size > maximum) {
        error_setg(errp, "prefault data requires a sealed file of 48..1048592 bytes");
        goto out;
    }
    data = g_malloc(st.st_size);
    while (done < st.st_size) {
        ssize_t got = pread(fd, data + done, st.st_size - done, done);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) {
            error_setg(errp, "incomplete prefault data");
            goto out;
        }
        done += got;
    }
    count = ldl_le_p(data + 12);
    if (memcmp(data, "IDAXPFT1", 8) || ldl_le_p(data + 8) != 1 ||
        !count || count > 32768 || st.st_size != 16 + (size_t)count * 32) {
        error_setg(errp, "invalid prefault data header or count");
        goto out;
    }
    values = g_new0(IdaxMapRange, count);
    rows = g_new0(IdaxMapRangeList, count);
    for (uint32_t n = 0; n < count; n++) {
        const uint8_t *p = data + 16 + (size_t)n * 32;
        values[n] = (IdaxMapRange) { .index = ldq_le_p(p),
            .generation = ldq_le_p(p + 8), .offset = ldq_le_p(p + 16),
            .length = ldq_le_p(p + 24) };
        rows[n].value = &values[n];
        rows[n].next = n + 1 < count ? &rows[n + 1] : NULL;
    }
    if (source_fdname) {
        IDaxState *s = device(errp);
        if (!s || !prefault_source_open(s, &source, has_source_only && source_only, errp)) goto out;
    }
    result = idax_prefault(rows, source_fdname ? &source : NULL,
                           has_source_only && source_only, errp);
out:
    g_free(rows);
    g_free(values);
    g_free(data);
    close(fd);
    if (source.data) munmap(source.data, source.size);
    if (source.fd >= 0) close(source.fd);
    if (result) {
        uint64_t elapsed = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
        result->decode_ns = elapsed - result->elapsed_ns;
        result->elapsed_ns = elapsed;
    }
    return result;
}

/* Each epoch has one KVM slot. Protection changes leave its host address and
 * backing object intact, so guest PTEs keep the same PFNs at publication. */
void qmp_x_idax_pool(uint64_t index, uint64_t generation, uint64_t layer,
                    uint64_t offset, uint64_t length, const char *fdname,
                    bool writable, Error **errp)
{
    IDaxState *s = device(errp);
    struct stat st;
    Binding *b;
    unsigned i;
    int fd, mode;
    if (!s) { return; }
    fd = monitor_get_fd(monitor_cur(), fdname, errp);
    if (fd < 0) { return; }
    mode = writable ? PROT_READ | PROT_WRITE : PROT_READ;
    if (index >= IDAX_MAX_BINDINGS || !generation || !layer || !length ||
        ((offset | length) & 4095) || offset >= s->capacity ||
        length > s->capacity - offset || fstat(fd, &st) ||
        (s->compact_windows && offset + length > s->capacity - IDAX_WINDOW_BYTES) ||
        !S_ISREG(st.st_mode) || length != st.st_size ||
        (writable && (fcntl(fd, F_GETFL) & O_ACCMODE) != O_RDWR) ||
        (!writable && ((st.st_mode & 0222) || (fcntl(fd, F_GETFL) & O_ACCMODE) != O_RDONLY))) {
        error_setg(errp, "invalid pool descriptor or range");
        goto out;
    }
    b = &s->bindings[index];
    if (b->ready && b->pool && b->generation == generation &&
        b->layer == layer && b->offset == offset && b->length == length &&
        b->device == st.st_dev && b->inode == st.st_ino && b->writable == writable)
        goto out;
    if (b->ready || b->prepared || generation <= b->generation) {
        error_setg(errp, "pool binding occupied or stale generation");
        goto out;
    }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *other = &s->bindings[i];
        if ((other->ready || other->prepared) && offset < other->offset + other->length &&
            other->offset < offset + length) {
            error_setg(errp, "pool overlaps a live binding");
            goto out;
        }
    }
    if (mmap(s->address + offset, length, mode, MAP_SHARED | MAP_FIXED,
             fd, 0) == MAP_FAILED) {
        int saved = errno;
        if (mmap(s->address + offset, length, PROT_READ,
                 MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0) == MAP_FAILED)
            abort();
        error_setg_errno(errp, saved, "map pool");
        goto out;
    }
    *b = (Binding) { .ready = true, .pool = true, .writable = writable,
        .generation = generation, .layer = layer, .offset = offset, .length = length,
        .device = st.st_dev, .inode = st.st_ino, .fd = fd, .lease = -1 };
    b->region = g_new0(MemoryRegion, 1);
    memory_region_init_ram_ptr(b->region, OBJECT(s), "idax-epoch", length,
                               s->address + offset);
    memory_region_set_readonly(b->region, !writable);
    memory_region_add_subregion_overlap(&s->data, offset, b->region, 1);
    return;
out:
    close(fd);
}

IdaxPoolPrepared *qmp_x_idax_prepare_pool(uint64_t index, uint64_t generation,
    uint64_t layer, IdaxPoolRangeList *ranges, bool has_huge, bool huge, Error **errp)
{
    IDaxState *s = device(errp);
    Binding *b;
    IdaxPoolRangeList *r;
    IdaxPoolPrepared *result;
    uint64_t total = 0, end = 0, started;
    const uint64_t chunk = 2ULL << 20;
    if (!s) { return NULL; }
    if (index >= IDAX_MAX_BINDINGS || !(b = &s->bindings[index])->ready ||
        !b->pool || !b->writable || b->generation != generation || b->layer != layer) {
        error_setg(errp, "unknown writable pool identity");
        return NULL;
    }
    for (r = ranges; r; r = r->next) {
        uint64_t off = r->value->offset, len = r->value->length;
        if (!len || ((off | len) & 4095) || off < end || off >= b->length ||
            len > b->length - off || len > (16ULL << 20) - total) {
            error_setg(errp, "invalid pool preparation range or batch size");
            return NULL;
        }
        total += len;
        end = off + len;
    }
    if (!total) {
        error_setg(errp, "empty pool preparation");
        return NULL;
    }
    result = g_new0(IdaxPoolPrepared, 1);
    started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    for (r = ranges; r; r = r->next) {
        void *address = s->address + b->offset + r->value->offset;
        uint64_t len = r->value->length;
        uintptr_t first = QEMU_ALIGN_UP((uintptr_t)address, chunk);
        uintptr_t last = QEMU_ALIGN_DOWN((uintptr_t)address + len, chunk);
        if (has_huge && huge && !((first - (uintptr_t)(s->address + b->offset)) & (chunk - 1))) {
            for (; first < last; first += chunk) {
                /* Seed one existing-or-zero page. Collapse fills the remaining
                 * sparse slots directly, avoiding 512 small page allocations. */
                if (!madvise((void *)first, 4096, MADV_POPULATE_WRITE) &&
                    !madvise((void *)first, chunk, MADV_COLLAPSE)) {
                    result->huge_bytes += chunk;
                } else {
                    result->huge_errors++;
                    result->huge_errno = errno;
                }
            }
        }
        /* Populate edges and any range whose huge-page attempt failed. */
        if (madvise(address, len, MADV_POPULATE_WRITE)) {
            error_setg_errno(errp, errno, "populate pool mapping");
            g_free(result);
            return NULL;
        }
        result->bytes += len;
    }
    result->elapsed_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    return result;
}

void qmp_x_idax_seal_pool(uint64_t index, uint64_t generation,
                        bool has_preserve_ept, bool preserve_ept, Error **errp)
{
    IDaxState *s = device(errp);
    Binding *b;
    if (!s) { return; }
    if (index >= IDAX_MAX_BINDINGS || !(b = &s->bindings[index])->ready ||
        !b->pool || b->generation != generation) {
        error_setg(errp, "unknown pool generation");
        return;
    }
    if (!b->writable) {
        if (has_preserve_ept && preserve_ept && !b->ept_sealed) {
            error_setg(errp, "pool was sealed without EPT preservation");
        }
        return;
    }
    if (has_preserve_ept && preserve_ept) {
        int ret, fd;
        char path[64];
        snprintf(path, sizeof(path), "/proc/self/fd/%d", b->fd);
        fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            error_setg_errno(errp, errno, "open read-only pool descriptor");
            return;
        }
        ret = kvm_idax_seal_memory(b->region, generation);
        if (ret) {
            if (b->region->readonly) {
                /* A partial slot operation closes all guest write paths.
                 * Keep that state visible; replay cannot claim preservation. */
                close(b->fd);
                b->fd = fd;
                b->writable = false;
            } else {
                close(fd);
            }
            error_setg_errno(errp, -ret, "KVM pool seal");
            return;
        }
        close(b->fd);
        b->fd = fd;
        b->writable = false;
        b->ept_sealed = true;
        return;
    }
    /* mprotect synchronously invalidates this HVA range through KVM's MMU
     * notifier. Subsequent KVM faults obtain read-only pages because FOLL_WRITE
     * fails on the protected VMA. Keep the memory slot: toggling its READONLY
     * flag requires deleting/recreating it and discards unrelated translations.
     * The read-only consumer mapping is registered as READONLY at creation. */
    if (mprotect(s->address + b->offset, b->length, PROT_READ)) {
        error_setg_errno(errp, errno, "protect sealed pool");
        return;
    }
    b->writable = false;
}

static int bind_owned(IDaxState *s, uint64_t index, uint64_t generation,
                      uint64_t layer, uint64_t offset, uint64_t length,
                      uint64_t file_offset, int fd, int lease, bool prepared, Error **errp)
{
    Binding *b;
    struct stat st;
    unsigned i;
    if (index >= IDAX_MAX_BINDINGS || !generation || !layer || !length ||
        ((offset | length | file_offset) & 4095) ||
        offset >= s->capacity || length > s->capacity - offset ||
        (s->compact_windows && offset + length > s->capacity - IDAX_WINDOW_BYTES) ||
        fstat(fd, &st) || !S_ISREG(st.st_mode) || (!prepared && (st.st_mode & 0222)) ||
        (fcntl(fd, F_GETFL) & O_ACCMODE) != O_RDONLY ||
        file_offset > st.st_size || length > st.st_size - file_offset) {
        error_setg(errp, "invalid, writable, unaligned or out-of-range binding");
        goto out;
    }
    b = &s->bindings[index];
    if ((b->ready || b->prepared) && b->generation == generation && b->layer == layer &&
        b->offset == offset && b->length == length &&
        b->file_offset == file_offset && b->device == st.st_dev &&
        b->inode == st.st_ino) {
        close(fd);
        close(lease);
        return 0; /* exact retry */
    }
    if (b->ready || b->prepared || generation <= b->generation) {
        error_setg(errp, "binding occupied or stale generation");
        goto out;
    }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *other = &s->bindings[i];
        if ((other->ready || other->prepared) && offset < other->offset + other->length &&
            other->offset < offset + length) {
            error_setg(errp, "address overlaps a live binding");
            goto out;
        }
    }
    /* The entire slot always has backing. Only unused zero placeholders are
     * replaced; mmap's MMU notifier invalidates any KVM placeholder mapping.
     * Existing file mappings never move. No body bytes are copied here. */
    void *staging = NULL;
    if (prepared) {
        staging = mmap(NULL, length, PROT_READ, MAP_SHARED, fd, file_offset);
        if (staging == MAP_FAILED) {
            error_setg_errno(errp, errno, "prepare source range");
            goto out;
        }
    } else if (mmap(s->address + offset, length, PROT_READ,
             MAP_SHARED | MAP_FIXED, fd, file_offset) == MAP_FAILED) {
        int saved_errno = errno;
        /* A failed MAP_FIXED must never leave an unbacked KVM slot. */
        if (mmap(s->address + offset, length, PROT_READ,
                 MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0) == MAP_FAILED) {
            error_report("idax: cannot restore backing after failed bind");
            exit(EXIT_FAILURE);
        }
        error_setg_errno(errp, saved_errno, "map immutable range");
        goto out;
    }
    *b = (Binding) { .ready = !prepared, .prepared = prepared, .staging = staging, .generation = generation, .layer = layer,
        .offset = offset, .length = length, .file_offset = file_offset,
        .device = st.st_dev, .inode = st.st_ino, .fd = fd, .lease = lease };
    if (!prepared && register_source(s, index)) {
        error_setg(errp, "register immutable source range");
        if (mmap(s->address + offset, length, PROT_READ,
             MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0) == MAP_FAILED) {
            error_report("idax: cannot restore backing after registration failure");
            exit(EXIT_FAILURE);
        }
        memset(b, 0, sizeof(*b));
        b->generation = generation;
        goto out;
    }
    return 1;
out:
    close(fd);
    close(lease);
    return -1;
}


void qmp_x_idax_bind(uint64_t index, uint64_t generation, uint64_t layer,
                    uint64_t offset, uint64_t length, uint64_t file_offset,
                    const char *fdname, const char *lease_fdname, Error **errp)
{
    IDaxState *s = device(errp);
    int fd, lease;
    if (!s) {
        return;
    }
    fd = monitor_get_fd(monitor_cur(), fdname, errp);
    if (fd < 0) {
        return;
    }
    lease = monitor_get_fd(monitor_cur(), lease_fdname, errp);
    if (lease < 0) {
        close(fd);
        return;
    }
    bind_owned(s, index, generation, layer, offset, length, file_offset,
               fd, lease, false, errp);
}

void qmp_x_idax_unbind(uint64_t index, uint64_t generation, Error **errp)
{
    IDaxState *s = device(errp);
    Binding *b;
    if (!s) {
        return;
    }
    if (index >= IDAX_MAX_BINDINGS) {
        error_setg(errp, "invalid binding index");
        return;
    }
    b = &s->bindings[index];
    if (b->generation != generation || b->refs) {
        error_setg(errp, "stale generation or guest references still live");
        return;
    }
    if (b->prepared) {
        munmap(b->staging, b->length);
        b->prepared = false;
        b->staging = NULL;
        close(b->fd);
        close(b->lease);
        return;
    }
    if (!b->ready) { return; }
    if (b->prefetch_registered) {
        int ret = kvm_idax_source(index, b->generation, 0, 0, true);
        if (ret) { error_setg_errno(errp, -ret, "release KVM source range"); return; }
        b->prefetch_registered = false;
    }
    if (mmap(s->address + b->offset, b->length, PROT_READ,
             MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0) == MAP_FAILED) {
        int saved_errno = errno;
        if (mmap(s->address + b->offset, b->length, b->writable ? PROT_READ | PROT_WRITE : PROT_READ,
                 MAP_SHARED | MAP_FIXED, b->fd, b->file_offset) == MAP_FAILED) {
            error_report("idax: cannot restore backing after failed unbind");
            exit(EXIT_FAILURE);
        }
        error_setg_errno(errp, saved_errno, "restore zero placeholder");
        return;
    }
    if (b->region) {
        memory_region_del_subregion(&s->data, b->region);
        object_unparent(OBJECT(b->region));
        g_free(b->region);
        b->region = NULL;
    }
    b->ready = false;
    if (b->mapping_managed && !b->writable && !b->pool)
        posix_fadvise(b->fd, b->file_offset, b->length, POSIX_FADV_DONTNEED);
    close(b->fd);
    close(b->lease); /* release the host catalog lease only after unmapping */
}

IdaxBindingList *qmp_x_query_idax(bool has_include_retired, bool include_retired,
                               Error **errp)
{
    IDaxState *s = device(errp);
    IdaxBindingList *head = NULL, **tail = &head;
    unsigned i;
    if (!s) {
        return NULL;
    }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        IdaxBinding *out;
        if (!b->ready && !(has_include_retired && include_retired && b->generation)) {
            continue;
        }
        out = g_new0(IdaxBinding, 1);
        *out = (IdaxBinding) { .index = i, .generation = b->generation,
            .layer = b->layer, .offset = b->offset, .length = b->length,
            .file_offset = b->file_offset, .device = b->device,
            .inode = b->inode, .refs = b->refs, .ready = b->ready, .prepared = b->prepared, .pool = b->pool, .writable = b->writable, .ept_sealed = b->ept_sealed };
        QAPI_LIST_APPEND(tail, out);
    }
    return head;
}

/* One descriptor pair and one command per source object. A failed batch
 * rolls back only newly installed records; exact retries remain untouched.
 * Retired generations stay monotonic, including rollback generations. */
static IdaxBindingList *bind_ranges_fds(IDaxState *s, bool prepared, uint64_t layer,
    int fd, int lease, IdaxBindRangeList *ranges, Error **errp)
{
    IdaxBindRangeList *r;
    IdaxBindingList *head = NULL, **tail = &head;
    uint64_t created[IDAX_MAX_BINDINGS];
    bool seen[IDAX_MAX_BINDINGS] = { false };
    unsigned n = 0, count = 0;
    int copy_fd, copy_lease, ret;
    for (r = ranges; r; r = r->next) {
        IdaxBindRange *e = r->value;
        if (++count > IDAX_MAX_BINDINGS || e->index >= IDAX_MAX_BINDINGS || seen[e->index]) {
            error_setg(errp, "invalid or duplicate batch index");
            goto rollback;
        }
        seen[e->index] = true;
    }
    if (!count) {
        error_setg(errp, "empty binding batch");
        goto rollback;
    }
    for (r = ranges; r; r = r->next) {
        IdaxBindRange *e = r->value;
        copy_fd = dup(fd);
        copy_lease = dup(lease);
        if (copy_fd < 0 || copy_lease < 0) {
            if (copy_fd >= 0) { close(copy_fd); }
            if (copy_lease >= 0) { close(copy_lease); }
            error_setg(errp, "duplicate batch descriptors");
            goto rollback;
        }
        ret = bind_owned(s, e->index, e->generation, layer, e->offset,
                         e->length, e->file_offset, copy_fd, copy_lease, prepared, errp);
        if (ret < 0) {
            goto rollback;
        }
        if (ret) {
            created[n++] = e->index;
        }
    }
    for (r = ranges; r; r = r->next) {
        uint64_t i = r->value->index;
        Binding *b = &s->bindings[i];
        IdaxBinding *out = g_new0(IdaxBinding, 1);
        *out = (IdaxBinding) { .index = i, .generation = b->generation,
            .layer = b->layer, .offset = b->offset, .length = b->length,
            .file_offset = b->file_offset, .device = b->device,
            .inode = b->inode, .refs = b->refs, .ready = b->ready, .prepared = b->prepared, .pool = b->pool, .writable = b->writable, .ept_sealed = b->ept_sealed };
        QAPI_LIST_APPEND(tail, out);
    }
    close(fd);
    close(lease);
    return head;
rollback:
    while (n) {
        uint64_t i = created[--n];
        Error *local_err = NULL;
        qmp_x_idax_unbind(i, s->bindings[i].generation, &local_err);
        if (local_err) {
            /* State remains queryable for controller recovery. */
            error_report_err(local_err);
        }
    }
    close(fd);
    close(lease);
    return NULL;
}

static IdaxBindingList *bind_ranges(bool prepared, uint64_t layer, const char *fdname,
    const char *lease_fdname, IdaxBindRangeList *ranges, Error **errp)
{
    IDaxState *s = device(errp);
    int fd, lease;
    if (!s) { return NULL; }
    fd = monitor_get_fd(monitor_cur(), fdname, errp);
    if (fd < 0) { return NULL; }
    lease = monitor_get_fd(monitor_cur(), lease_fdname, errp);
    if (lease < 0) { close(fd); return NULL; }
    return bind_ranges_fds(s, prepared, layer, fd, lease, ranges, errp);
}

IdaxBindingList *qmp_x_idax_prepare_more(uint64_t layer, uint64_t source_binding,
    uint64_t source_generation, IdaxBindRangeList *ranges, Error **errp)
{
    IDaxState *s = device(errp);
    Binding *b;
    int fd, lease;
    if (!s) { return NULL; }
    if (source_binding >= IDAX_MAX_BINDINGS) {
        error_setg(errp, "invalid prepared source binding");
        return NULL;
    }
    b = &s->bindings[source_binding];
    if ((!b->prepared && !b->ready) || b->layer != layer || b->generation != source_generation) {
        error_setg(errp, "stale prepared source binding");
        return NULL;
    }
    /* Reuse the already validated source and shared lease. Each added range
     * still passes the same identity, EOF, alignment and aperture checks. */
    fd = dup(b->fd);
    lease = dup(b->lease);
    if (fd < 0 || lease < 0) {
        if (fd >= 0) { close(fd); }
        if (lease >= 0) { close(lease); }
        error_setg_errno(errp, errno, "duplicate prepared source");
        return NULL;
    }
    return bind_ranges_fds(s, true, layer, fd, lease, ranges, errp);
}

IdaxBindingList *qmp_x_idax_bind_ranges(uint64_t layer, const char *fdname,
    const char *lease_fdname, IdaxBindRangeList *ranges, Error **errp)
{
    return bind_ranges(false, layer, fdname, lease_fdname, ranges, errp);
}
IdaxBindingList *qmp_x_idax_prepare_ranges(uint64_t layer, const char *fdname,
    const char *lease_fdname, IdaxBindRangeList *ranges, Error **errp)
{
    return bind_ranges(true, layer, fdname, lease_fdname, ranges, errp);
}
IdaxBindingList *qmp_x_idax_activate(uint64_t layer, uint64_t device_id, uint64_t inode, Error **errp)
{
    IDaxState *s = device(errp);
    IdaxBindingList *head = NULL, **tail = &head;
    unsigned i;
    struct stat st;
    bool found = false;
    if (!s) { return NULL; }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        if ((!b->ready && !b->prepared) || b->layer != layer) { continue; }
        found = true;
        if (b->device != device_id || b->inode != inode || fstat(b->fd, &st) ||
            st.st_dev != device_id || st.st_ino != inode || (st.st_mode & 0222) ||
            b->file_offset > st.st_size || b->length > st.st_size - b->file_offset) {
            error_setg(errp, "prepared source is not immutable or identity changed");
            return NULL;
        }
    }
    if (!found) { error_setg(errp, "unknown prepared source"); return NULL; }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        if (!b->prepared || b->layer != layer) { continue; }
        if (mremap(b->staging, b->length, b->length, MREMAP_MAYMOVE | MREMAP_FIXED,
                   s->address + b->offset) == MAP_FAILED) {
            int saved_errno = errno;
            /* MREMAP_FIXED may unmap the destination before failing to move
             * the source. Keep every byte of the KVM slot backed on retry. */
            if (mmap(s->address + b->offset, b->length, PROT_READ,
                     MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0) == MAP_FAILED) {
                error_report("idax: cannot restore backing after failed activation");
                exit(EXIT_FAILURE);
            }
            error_setg_errno(errp, saved_errno, "activate prepared mapping");
            return NULL; /* successfully moved ranges remain queryable on retry */
        }
        b->staging = NULL;
        b->prepared = false;
        b->ready = true;
    }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        IdaxBinding *out;
        if (!b->ready || b->layer != layer) { continue; }
        out = g_new0(IdaxBinding, 1);
        *out = (IdaxBinding) { .index = i, .generation = b->generation,
            .layer = b->layer, .offset = b->offset, .length = b->length,
            .file_offset = b->file_offset, .device = b->device,
            .inode = b->inode, .refs = b->refs, .ready = true, .prepared = false, .pool = b->pool, .writable = b->writable, .ept_sealed = b->ept_sealed };
        QAPI_LIST_APPEND(tail, out);
    }
    return head;
}
void qmp_x_idax_cancel(uint64_t layer, Error **errp)
{
    IDaxState *s = device(errp);
    unsigned i;
    if (!s) { return; }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        if (b->prepared && b->layer == layer) {
            qmp_x_idax_unbind(i, b->generation, errp);
            if (*errp) { return; }
        }
    }
}

static uint64_t control_read(void *opaque, hwaddr addr, unsigned size)
{
    IDaxState *s = opaque;
    Binding *b;
    unsigned index;
    switch (addr) {
    case IDAX_REG_VERSION: return IDAX_VERSION;
    case IDAX_REG_CAPACITY: return s->capacity;
    case IDAX_REG_RESULT: return s->result;
    case IDAX_REG_COMPLETE: return s->complete_mask;
    }
    if (addr < IDAX_TABLE) {
        return 0;
    }
    index = (addr - IDAX_TABLE) / IDAX_RECORD_SIZE;
    if (index >= IDAX_MAX_BINDINGS) {
        return 0;
    }
    b = &s->bindings[index];
    switch ((addr - IDAX_TABLE) % IDAX_RECORD_SIZE) {
    case IDAX_READY: return b->ready;
    case IDAX_OFFSET: return b->offset;
    case IDAX_LENGTH: return b->length;
    case IDAX_GENERATION: return b->generation;
    case IDAX_LAYER: return b->layer;
    case IDAX_REFS: return b->refs;
    case IDAX_FILE_OFFSET: return b->file_offset;
    case IDAX_FLAGS: return (b->pool ? IDAX_BINDING_POOL : 0) |
                           (b->writable ? IDAX_BINDING_WRITABLE : 0);
    default: return 0;
    }
}

static void control_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    IDaxState *s = opaque;
    Binding *b;
    if (addr == IDAX_REG_COMPLETE) {
        s->complete_mask &= ~value;
        pci_set_irq(&s->parent, !!s->complete_mask);
    } else if (addr == IDAX_REG_PREPARE) {
        runtime_map(s, value);
    } else if (addr == IDAX_REG_WINDOW) {
        window_command(s, value);
    } else if (addr == IDAX_REG_SELECT) {
        s->selected = value;
    } else if (addr == IDAX_REG_GENERATION) {
        s->generation = value;
    } else if (addr == IDAX_REG_HOLD) {
        s->result = 1;
        if (s->selected >= IDAX_MAX_BINDINGS) {
            return;
        }
        b = &s->bindings[s->selected];
        if (!b->ready || b->generation != s->generation) {
            return;
        }
        if (value == IDAX_ACQUIRE && b->refs < UINT64_MAX) {
            b->refs++;
            s->result = 0;
        } else if (value == IDAX_RELEASE && b->refs) {
            b->refs--;
            s->result = 0;
        }
    }
}

static const MemoryRegionOps control_ops = {
    .read = control_read, .write = control_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 8, .max_access_size = 8 },
    .impl = { .min_access_size = 8, .max_access_size = 8 },
};

static int native_pre_save(void *opaque)
{
    IDaxState *s = opaque;
    unsigned i;
    if (!s->external_sources) return -EINVAL;
    run_on_cpu(mapping_cpu(), mapping_barrier, RUN_ON_CPU_HOST_PTR(NULL));
    if (s->mapping_inflight) return -EBUSY;
    s->migration_capacity = s->capacity;
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        if (b->pool || b->prepared || b->writable) return -EBUSY;
        s->saved[i] = (NativeBindingState) { b->ready, b->generation,
            b->layer, b->offset, b->length, b->file_offset, b->refs, b->device, b->inode };
    }
    {
        int ret = windows_save(s);
        if (!ret) ret = hints_save(s);
        if (ret) {
            windows_save_done(s);
            hints_save_done(s);
        }
        return ret;
    }
}

static int native_post_load(void *opaque, int version)
{
    IDaxState *s = opaque;
    unsigned i;
    if (!s->external_sources || s->migration_capacity != s->capacity) return -EINVAL;
    /* The controller restores authorized read-only descriptors before loading
     * RAM. A migration stream cannot introduce a path or rebind an identity. */
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        Binding *b = &s->bindings[i];
        NativeBindingState *a = &s->saved[i];
        if (b->ready != a->ready || b->pool || b->prepared || b->writable) return -EINVAL;
        if (a->ready && (b->generation != a->generation || b->layer != a->layer ||
            b->offset != a->offset || b->length != a->length ||
            b->file_offset != a->file_offset || b->device != a->device || b->inode != a->inode))
            return -EINVAL;
    }
    for (i = 0; i < IDAX_MAX_BINDINGS; i++) {
        s->bindings[i].refs = s->saved[i].refs;
        s->bindings[i].generation = s->saved[i].generation;
    }
    if (version >= 3) {
        int ret = windows_load(s);
        if (ret) return ret;
    }
    if (version >= 4 && !hints_valid(s, version)) return -EINVAL;
    pci_set_irq(&s->parent, !!s->complete_mask);
    return 0;
}

static const VMStateDescription native_binding_state = {
    .name = "idax/native-binding", .version_id = 1, .minimum_version_id = 1,
    .fields = (VMStateField[]) {
        VMSTATE_BOOL(ready, NativeBindingState),
        VMSTATE_UINT64(generation, NativeBindingState),
        VMSTATE_UINT64(layer, NativeBindingState),
        VMSTATE_UINT64(offset, NativeBindingState),
        VMSTATE_UINT64(length, NativeBindingState),
        VMSTATE_UINT64(file_offset, NativeBindingState),
        VMSTATE_UINT64(refs, NativeBindingState),
        VMSTATE_UINT64(device, NativeBindingState),
        VMSTATE_UINT64(inode, NativeBindingState), VMSTATE_END_OF_LIST()
    }
};

static int native_save_done(void *opaque)
{
    windows_save_done(opaque);
    hints_save_done(opaque);
    return 0;
}

static const VMStateDescription native_vmstate = {
    .name = "idax/native", .version_id = 4, .minimum_version_id = 2,
    .pre_save = native_pre_save, .post_load = native_post_load,
    .post_save = native_save_done,
    .fields = (VMStateField[]) {
        VMSTATE_PCI_DEVICE(parent, IDaxState),
        VMSTATE_UINT64(migration_capacity, IDaxState),
        VMSTATE_UINT64(selected, IDaxState), VMSTATE_UINT64(generation, IDaxState),
        VMSTATE_UINT64(result, IDaxState),
        VMSTATE_UINT64_V(complete_mask, IDaxState, 2),
        VMSTATE_STRUCT_ARRAY(saved, IDaxState, IDAX_MAX_BINDINGS, 1,
            native_binding_state, NativeBindingState),
        VMSTATE_INT32_V(saved_window_count, IDaxState, 3),
        VMSTATE_VALIDATE("window count bound", windows_count_valid),
        VMSTATE_STRUCT_VARRAY_ALLOC(saved_windows, IDaxState, saved_window_count, 3,
            native_window_state, NativeWindow),
        VMSTATE_BOOL_V(saved_hints_enabled, IDaxState, 4),
        VMSTATE_INT32_V(saved_hint_count, IDaxState, 4),
        VMSTATE_VALIDATE("hint count bound", hints_count_valid),
        VMSTATE_STRUCT_VARRAY_ALLOC(saved_hints, IDaxState, saved_hint_count, 4,
            native_hint_state, NativeHint), VMSTATE_END_OF_LIST()
    }
};

static void realize(PCIDevice *pci, Error **errp)
{
    IDaxState *s = IDAX(pci);
    void *reservation;
    size_t head, alignment = 2 << 20;
    if (s->restore_hints && !s->retained_hints) {
        error_setg(errp, "restore-hints requires retained-hints");
        return;
    }
    if (s->hint_prefault && !s->restore_hints) {
        error_setg(errp, "hint-prefault requires restore-hints");
        return;
    }
    if (s->hint_prefault_limit < 4096 || s->hint_prefault_limit > (16ULL << 20) ||
        (s->hint_prefault_limit & 4095)) {
        error_setg(errp, "hint-prefault-limit must be page aligned and at most 16 MiB");
        return;
    }
    if (s->capacity < IDAX_CAPACITY || s->capacity > (128ULL << 30) ||
        !is_power_of_2(s->capacity)) {
        error_setg(errp, "aperture-size must be a power of two from 4 to 128 GiB");
        return;
    }
    if (!kvm_enabled() || !kvm_readonly_mem_enabled()) {
        error_setg(errp, "incremental-dax requires KVM_CAP_READONLY_MEM");
        return;
    }
    if (msi_init(pci, 0, 1, true, false, errp)) return;
    reservation = mmap(NULL, s->capacity + alignment, PROT_READ,
                      MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (reservation == MAP_FAILED) {
        error_setg_errno(errp, errno, "reserve DAX address space");
        return;
    }
    s->address = (void *)QEMU_ALIGN_UP((uintptr_t)reservation, alignment);
    head = s->address - reservation;
    if (head) {
        munmap(reservation, head);
    }
    munmap(s->address + s->capacity, alignment - head);
    memory_region_init(&s->data, OBJECT(s), "idax-data", s->capacity);
    memory_region_init_ram_ptr(&s->backing, OBJECT(s), "idax-sources",
                               s->capacity, s->address);
    memory_region_set_readonly(&s->backing, true);
    memory_region_add_subregion(&s->data, 0, &s->backing);
    if (s->compact_windows) s->windows = g_tree_new_full(window_compare, NULL, NULL, g_free);
    memory_region_init_io(&s->control, OBJECT(s), &control_ops, s,
                         "idax-control", IDAX_CTRL_SIZE);
    pci_config_set_interrupt_pin(pci->config, 1);
    pci_register_bar(pci, 0, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->control);
    pci_register_bar(pci, 2, PCI_BASE_ADDRESS_SPACE_MEMORY |
                     PCI_BASE_ADDRESS_MEM_TYPE_64 | PCI_BASE_ADDRESS_MEM_PREFETCH,
                     &s->data);
    if (!s->external_sources) {
        error_setg(&s->migration_blocker, "Enable external-sources for native binding restoration");
        migrate_add_blocker(&s->migration_blocker, &error_fatal);
    }
}

static Property properties[] = {
    DEFINE_PROP_SIZE("aperture-size", IDaxState, capacity, IDAX_CAPACITY),
    DEFINE_PROP_BOOL("external-sources", IDaxState, external_sources, false),
    DEFINE_PROP_BOOL("compact-windows", IDaxState, compact_windows, false),
    DEFINE_PROP_BOOL("prefault-profile", IDaxState, prefault_profile, false),
    DEFINE_PROP_BOOL("window-eager-prefault", IDaxState, window_eager_prefault, true),
    DEFINE_PROP_BOOL("retained-hints", IDaxState, retained_hints, false),
    DEFINE_PROP_BOOL("restore-hints", IDaxState, restore_hints, false),
    DEFINE_PROP_BOOL("hint-prefault", IDaxState, hint_prefault, false),
    DEFINE_PROP_SIZE("hint-prefault-limit", IDaxState, hint_prefault_limit, 2ULL << 20),
    DEFINE_PROP_BOOL("file-thp", IDaxState, file_thp, false),
    DEFINE_PROP_END_OF_LIST(),
};

static void class_init(ObjectClass *klass, void *data)
{
    PCIDeviceClass *pc = PCI_DEVICE_CLASS(klass);
    DeviceClass *dc = DEVICE_CLASS(klass);
    pc->realize = realize;
    pc->vendor_id = IDAX_VENDOR;
    pc->device_id = IDAX_DEVICE;
    pc->revision = IDAX_VERSION;
    pc->class_id = PCI_CLASS_MEMORY_RAM;
    dc->desc = "Experimental immutable layered DAX export";
    dc->hotpluggable = false;
    dc->vmsd = &native_vmstate;
    device_class_set_props(dc, properties);
}

static void instance_finalize(Object *object)
{
    IDaxState *s = IDAX(object);
    windows_save_done(s);
    hints_save_done(s);
}

static const TypeInfo info = {
    .name = TYPE_IDAX, .parent = TYPE_PCI_DEVICE,
    .instance_size = sizeof(IDaxState), .class_init = class_init,
    .instance_finalize = instance_finalize,
    .interfaces = (InterfaceInfo[]) { { INTERFACE_CONVENTIONAL_PCI_DEVICE }, {} },
};
static void register_types(void) { type_register_static(&info); }
type_init(register_types)
