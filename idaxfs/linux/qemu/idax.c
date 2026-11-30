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
#include "sysemu/kvm.h"
#include "monitor/monitor.h"
#include "migration/blocker.h"
#include "migration/vmstate.h"
#include "idax-protocol.h"
#include "sysemu/cpus.h"
#include "hw/core/cpu.h"
#include <sys/ioctl.h>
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
    ret = kvm_idax_source(index, b->generation, s->parent.io_regions[2].addr + b->offset,
        b->length, false);
    if (ret == -ENOTTY) { s->source_prefetch = -1; return 0; }
    if (!ret) {
        s->source_prefetch = 1; b->prefetch_registered = true;
        if (s->source_adaptive) ret = kvm_idax_source_policy(index, b->generation, true);
    }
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
} Prefault;

static void prefault_cpu(CPUState *cpu, run_on_cpu_data data)
{
    Prefault *p = data.host_ptr;
    while (p->range.size) {
        uint64_t remaining = p->range.size;
        int ret = ioctl(cpu->kvm_fd, KVM_PRE_FAULT_MEMORY, &p->range);
        if (ret < 0) ret = -errno;
        p->calls++;
        if (ret < 0 && ret != -EINTR) { p->error = -ret; break; }
        if (ret >= 0 && p->range.size == remaining) { p->error = EIO; break; }
    }
}

typedef struct PrefaultBatch {
    IDaxState *s;
    IdaxMapRangeList *ranges;
    IdaxMapResult *result;
    uint64_t base, stopped;
    int error;
} PrefaultBatch;

static void prepare_file_huge(IDaxState *s, uint64_t index, uint64_t offset, uint64_t length)
{
    Binding *b = &s->bindings[index];
    uintptr_t start, end;
    uint64_t started;
    if (length >= (64 << 10)) {
        started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        madvise(s->address + offset, length, MADV_WILLNEED);
        s->readahead_bytes += length;
        s->readahead_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    }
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
        madvise((void *)start, 2 << 20, MADV_HUGEPAGE);
        if (madvise((void *)start, 2 << 20, 25 /* MADV_COLLAPSE */)) { s->huge_errors++; s->huge_errno = errno; }
        else {
            s->huge_bytes += 2 << 20;
            b->collapse_until = start + (2 << 20);
        }
    }
    s->huge_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
}

static void prefault_batch_cpu(CPUState *cpu, run_on_cpu_data data)
{
    PrefaultBatch *batch = data.host_ptr;
    IdaxMapRangeList *row;
    /* References were acquired under BQL. File collapse and KVM population
     * can run alongside guest cache/PTE handoff on another vCPU. */
    qemu_mutex_unlock_iothread();
    for (row = batch->ranges; row; row = row->next) {
        IdaxMapRange *r = row->value;
        Prefault p = { .range = { .gpa = batch->base + r->offset, .size = r->length } };
        prepare_file_huge(batch->s, r->index, r->offset, r->length);
        prefault_cpu(cpu, RUN_ON_CPU_HOST_PTR(&p));
        batch->result->bytes += r->length - p.range.size;
        batch->result->calls += p.calls;
        if (p.error) {
            batch->error = p.error;
            batch->stopped = r->offset + r->length - p.range.size;
            break;
        }
        batch->result->ranges++;
    }
    qemu_mutex_lock_iothread();
    for (row = batch->ranges; row; row = row->next)
        batch->s->bindings[row->value->index].refs--;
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
        prepare_file_huge(s, request->words[0], request->words[2], request->words[3]);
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

static void runtime_map(IDaxState *s, uint64_t dma)
{
    RuntimeMap *r = g_new0(RuntimeMap, 1);
    Binding *b;
    r->s = s;
    r->dma = dma;
    if (pci_dma_read(&s->parent, dma, r->words, sizeof(r->words)) != MEMTX_OK) {
        g_free(r);
        return;
    }
    if (r->words[0] >= IDAX_MAX_BINDINGS || r->words[5] > IDAX_MAP_HINT) goto invalid;
    b = &s->bindings[r->words[0]];
    if (!b->ready || b->pool || b->writable || b->generation != r->words[1] ||
        !r->words[3] || r->words[3] > (r->words[5] == IDAX_MAP_HINT ? (8 << 20) : (2 << 20)) ||
        ((r->words[2] | r->words[3]) & 4095) || r->words[2] < b->offset ||
        r->words[2] - b->offset >= b->length ||
        r->words[3] > b->length - (r->words[2] - b->offset) ||
        s->mapping_inflight + r->words[3] > IDAX_MAP_BUDGET) goto invalid;
    b->refs++;
    s->mapping_requests++;
    if (r->words[5] == IDAX_MAP_HINT) {
        bool policy_huge = false;
        /* Policy changes are cheap and must precede the demand fault: issuing
         * them on another vCPU lets normal readahead fill small folios first. */
        if (s->file_thp) {
            uint64_t start = MAX(QEMU_ALIGN_DOWN(r->words[2], 2 << 20), b->offset);
            uint64_t end = MIN(QEMU_ALIGN_UP(r->words[2] + r->words[3], 2 << 20), b->offset + b->length);
            if (!s->source_adaptive || r->words[3] >= s->source_dense_hint) {
                if (madvise(s->address + start, end - start, MADV_HUGEPAGE)) {
                    b->refs--; goto invalid;
                }
                if (s->source_adaptive) madvise(s->address + start, end - start, MADV_NORMAL);
                policy_huge = true;
            }
            if (s->source_adaptive && r->words[3] < s->source_dense_hint) {
                uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
                madvise(s->address + r->words[2], r->words[3], MADV_WILLNEED);
                s->readahead_bytes += r->words[3];
                s->readahead_ns += qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
            }
        }
        s->mapping_hint_requests++;
        s->mapping_hint_bytes += r->words[3];
        if (s->source_adaptive && kvm_idax_source_hint(r->words[0], b->generation,
                s->parent.io_regions[2].addr + r->words[2], r->words[3])) {
            b->refs--; goto invalid;
        }
        r->words[4] = policy_huge ? IDAX_MAP_POLICY_HUGE : 0;
        r->words[5] = 0; r->words[7] = r->words[6];
        pci_dma_write(&s->parent, dma + 4 * 8, &r->words[4], 4 * 8);
        b->refs--; runtime_complete(s, r->words[6] & 1); g_free(r); return;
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
    runtime_complete(s, r->words[6] & 1);
    g_free(r);
}

static void mapping_barrier(CPUState *cpu, run_on_cpu_data data) { }

IdaxMappingStats *qmp_x_idax_query_mapping(Error **errp)
{
    IDaxState *s = device(errp);
    IdaxMappingStats *r;
    if (!s) return NULL;
    run_on_cpu(mapping_cpu(), mapping_barrier, RUN_ON_CPU_HOST_PTR(NULL));
    r = g_new0(IdaxMappingStats, 1);
    *r = (IdaxMappingStats) { .requests = s->mapping_requests, .bytes = s->mapping_bytes,
        .predictions = s->mapping_predictions, .hint_requests = s->mapping_hint_requests,
        .hint_bytes = s->mapping_hint_bytes, .inflight = s->mapping_inflight,
        .peak = s->mapping_peak, .huge_bytes = s->huge_bytes, .huge_ns = s->huge_ns,
        .huge_errors = s->huge_errors, .huge_errno = s->huge_errno, .file_thp = s->file_thp,
        .source_prefetch = s->source_prefetch > 0, .readahead_bytes = s->readahead_bytes,
        .readahead_ns = s->readahead_ns };
    return r;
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
}

IdaxMapResult *qmp_x_idax_prefault(IdaxMapRangeList *ranges, Error **errp)
{
    IDaxState *s = device(errp);
    IdaxMapRangeList *row;
    IdaxMapResult *result;
    uint64_t started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    if (!s) return NULL;
    /* Validate the complete batch before performing any preparation. */
    for (row = ranges; row; row = row->next) {
        IdaxMapRange *r = row->value;
        Binding *b;
        if (r->index >= IDAX_MAX_BINDINGS) goto invalid;
        b = &s->bindings[r->index];
        if (!b->ready || b->pool || b->writable || b->generation != r->generation ||
            !r->length || ((r->offset | r->length) & 4095) ||
            r->offset < b->offset || r->offset - b->offset >= b->length ||
            r->length > b->length - (r->offset - b->offset)) goto invalid;
        if (register_source(s, r->index)) goto invalid;
    }
    result = g_new0(IdaxMapResult, 1);
    {
        PrefaultBatch batch = { .s = s, .ranges = ranges, .result = result,
            .base = s->parent.io_regions[2].addr };
        for (row = ranges; row; row = row->next)
            s->bindings[row->value->index].refs++;
        run_on_cpu(mapping_cpu(), prefault_batch_cpu, RUN_ON_CPU_HOST_PTR(&batch));
        if (batch.error) {
            error_setg_errno(errp, batch.error, "IDAX prefault stopped at aperture offset 0x%" PRIx64,
                batch.stopped);
            g_free(result);
            return NULL;
        }
    }
    result->elapsed_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
    return result;
invalid:
    error_setg(errp, "invalid immutable prefault range or generation");
    return NULL;
}

IdaxMapResult *qmp_x_idax_prefault_data(const char *fdname, Error **errp)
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
    if (fd < 0) return NULL;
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
    result = qmp_x_idax_prefault(rows, errp);
    if (result) result->elapsed_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started;
out:
    g_free(rows);
    g_free(values);
    g_free(data);
    close(fd);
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
    return 0;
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

static const VMStateDescription native_vmstate = {
    .name = "idax/native", .version_id = 2, .minimum_version_id = 2,
    .pre_save = native_pre_save, .post_load = native_post_load,
    .fields = (VMStateField[]) {
        VMSTATE_PCI_DEVICE(parent, IDaxState),
        VMSTATE_UINT64(migration_capacity, IDaxState),
        VMSTATE_UINT64(selected, IDaxState), VMSTATE_UINT64(generation, IDaxState),
        VMSTATE_UINT64(result, IDaxState),
        VMSTATE_UINT64_V(complete_mask, IDaxState, 2),
        VMSTATE_STRUCT_ARRAY(saved, IDaxState, IDAX_MAX_BINDINGS, 1,
            native_binding_state, NativeBindingState), VMSTATE_END_OF_LIST()
    }
};

static void realize(PCIDevice *pci, Error **errp)
{
    IDaxState *s = IDAX(pci);
    void *reservation;
    size_t head, alignment = 2 << 20;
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

static const TypeInfo info = {
    .name = TYPE_IDAX, .parent = TYPE_PCI_DEVICE,
    .instance_size = sizeof(IDaxState), .class_init = class_init,
    .interfaces = (InterfaceInfo[]) { { INTERFACE_CONVENTIONAL_PCI_DEVICE }, {} },
};
static void register_types(void) { type_register_static(&info); }
type_init(register_types)
