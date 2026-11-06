/* SPDX-License-Identifier: GPL-2.0-only */
/* A real KVM guest with flat 32-bit addresses; no guest OS or prefault pass. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/kvm.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define CAP_SEAL 0x49444158
struct seal {
    uint32_t slot, flags;
    uint64_t gpa, hva, size, epoch;
};
#define SEAL _IOW(KVMIO, 0xe0, struct seal)
#define GPA 0x1000000
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%s:%d: %s: %s\n", \
    __FILE__, __LINE__, #x, strerror(errno)); exit(1); } } while (0)

static uint64_t ns(void)
{
    struct timespec ts;
    CHECK(!clock_gettime(CLOCK_MONOTONIC, &ts));
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static uint64_t stat_value(int fd, const char *name)
{
    struct kvm_stats_header h;
    CHECK(pread(fd, &h, sizeof(h), 0) == sizeof(h));
    size_t size = sizeof(struct kvm_stats_desc) + h.name_size;
    struct kvm_stats_desc *d = malloc(size);
    CHECK(d);
    for (unsigned i = 0; i < h.num_desc; i++) {
        CHECK(pread(fd, d, size, h.desc_offset + i * size) == (ssize_t)size);
        if (!strcmp(d->name, name)) {
            uint64_t value;
            CHECK(d->size == 1);
            CHECK(pread(fd, &value, sizeof(value), h.data_offset + d->offset) == sizeof(value));
            free(d);
            return value;
        }
    }
    fprintf(stderr, "missing statistic: %s\n", name);
    exit(1);
}

static void regs(int vcpu, uint64_t rip, uint32_t first, uint32_t pages)
{
    struct kvm_regs r = {.rip = rip, .rflags = 2, .rsi = first, .rcx = pages};
    CHECK(!ioctl(vcpu, KVM_SET_REGS, &r));
}

static void run(int vcpu, struct kvm_run *run, unsigned reason)
{
    CHECK(!ioctl(vcpu, KVM_RUN, 0));
    if (run->exit_reason != reason) {
        fprintf(stderr, "exit=%u expected=%u hardware=%llu\n", run->exit_reason,
            reason, (unsigned long long)run->fail_entry.hardware_entry_failure_reason);
        exit(1);
    }
}

struct racing { int vcpu; struct kvm_run *run; };
static void *writer(void *p)
{
    struct racing *r = p;
    run(r->vcpu, r->run, KVM_EXIT_MMIO);
    return NULL;
}

int main(int argc, char **argv)
{
    int pages = argc > 1 ? atoi(argv[1]) : 65536;
    int race = argc > 2 && !strcmp(argv[2], "race");
    int huge = argc > 2 && !strcmp(argv[2], "huge");
    CHECK(pages >= 2 && pages <= 65536);
    size_t length = (size_t)pages * 4096;
    int kvm = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    CHECK(kvm >= 0);
    CHECK(ioctl(kvm, KVM_CHECK_EXTENSION, CAP_SEAL) == 1);
    int vm = ioctl(kvm, KVM_CREATE_VM, 0);
    CHECK(vm >= 0);
    uint8_t *code = mmap(NULL, 0x100000, PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    size_t alignment = 2 << 20;
    uint8_t *area = mmap(NULL, length + alignment, PROT_READ | PROT_WRITE,
                        (huge ? MAP_PRIVATE : MAP_SHARED) | MAP_ANONYMOUS, -1, 0);
    CHECK(area != MAP_FAILED);
    uint8_t *pool = (void *)(((uintptr_t)area + alignment - 1) & ~(alignment - 1));
    size_t prefix = pool - area;
    if (prefix)
        CHECK(!munmap(area, prefix));
    CHECK(!munmap(pool + length, alignment - prefix));
    CHECK(code != MAP_FAILED && pool != MAP_FAILED);
    CHECK(!madvise(pool, length, huge ? MADV_HUGEPAGE : MADV_NOHUGEPAGE));
    memset(pool, 0x31, length);
    struct kvm_userspace_memory_region mem = {.slot = 0, .memory_size = 0x100000,
        .userspace_addr = (uintptr_t)code};
    CHECK(!ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem));
    mem = (struct kvm_userspace_memory_region){.slot = 1, .guest_phys_addr = GPA,
        .memory_size = length, .userspace_addr = (uintptr_t)pool};
    CHECK(!ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem));
    int vcpu = ioctl(vm, KVM_CREATE_VCPU, 0);
    CHECK(vcpu >= 0);
    int run_size = ioctl(kvm, KVM_GET_VCPU_MMAP_SIZE, 0);
    CHECK(run_size > 0);
    struct kvm_run *state = mmap(NULL, run_size, PROT_READ | PROT_WRITE, MAP_SHARED, vcpu, 0);
    CHECK(state != MAP_FAILED);
    struct kvm_sregs s;
    CHECK(!ioctl(vcpu, KVM_GET_SREGS, &s));
    s.cs = (struct kvm_segment){.base = 0, .limit = 0xffffffff, .selector = 8,
        .type = 11, .present = 1, .s = 1, .g = 1, .db = 1};
    s.ds = s.es = s.ss = s.fs = s.gs = s.cs;
    s.ds.type = s.es.type = s.ss.type = s.fs.type = s.gs.type = 3;
    s.cr0 = 0x11;
    s.cr3 = s.cr4 = s.efer = 0;
    CHECK(!ioctl(vcpu, KVM_SET_SREGS, &s));
    const uint8_t read_code[] = {0x8b, 0x06, 0x81, 0xc6, 0, 0x10, 0, 0,
                                 0xe2, 0xf6, 0xe6, 0xe9, 0xf4};
    const uint8_t write_code[] = {0xc6, 0x06, 0x5a, 0xe6, 0xe9, 0xf4};
    const uint8_t race_code[] = {0xfe, 0x06, 0xeb, 0xfc}; /* incb (%esi); loop */
    memcpy(code + 0x1000, read_code, sizeof(read_code));
    memcpy(code + 0x2000, write_code, sizeof(write_code));
    memcpy(code + 0x3000, race_code, sizeof(race_code));
    int stats = ioctl(vcpu, KVM_GET_STATS_FD, 0);
    CHECK(stats >= 0);
    /* Leave one page without a secondary mapping. */
    regs(vcpu, 0x1000, GPA, pages - 1);
    run(vcpu, state, KVM_EXIT_IO);
    if (huge) {
        int vmstats = ioctl(vm, KVM_GET_STATS_FD, 0);
        CHECK(vmstats >= 0);
        CHECK(stat_value(vmstats, "pages_2m") > 0);
        close(vmstats);
    }
    uint64_t before = stat_value(stats, "pf_fixed");
    uint64_t start = ns();
    regs(vcpu, 0x1000, GPA, pages - 1);
    run(vcpu, state, KVM_EXIT_IO);
    uint64_t hot = ns() - start;
    CHECK(stat_value(stats, "pf_fixed") == before);
    struct seal seal = {.slot = 1, .gpa = GPA, .hva = (uintptr_t)pool,
                        .size = length, .epoch = 7};
    struct seal invalid = seal;
    invalid.size -= 4096;
    CHECK(ioctl(vm, SEAL, &invalid) == -1 && errno == EINVAL);
    pthread_t thread;
    struct racing racing = {vcpu, state};
    if (race) {
        regs(vcpu, 0x3000, GPA, 1);
        CHECK(!pthread_create(&thread, NULL, writer, &racing));
        usleep(2000);
    }
    start = ns();
    CHECK(!ioctl(vm, SEAL, &seal));
    uint64_t seal_ns = ns() - start;
    if (race) {
        CHECK(!pthread_join(thread, NULL));
        CHECK(state->mmio.is_write && state->mmio.phys_addr == GPA);
    }
    uint8_t saved = pool[0];
    CHECK(!ioctl(vm, SEAL, &seal));
    invalid = seal;
    invalid.epoch++;
    CHECK(ioctl(vm, SEAL, &invalid) == -1 && errno == ESTALE);
    CHECK(ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem) == -1 && errno == EINVAL);
    before = stat_value(stats, "pf_fixed");
    start = ns();
    regs(vcpu, 0x1000, GPA, pages - 1);
    run(vcpu, state, KVM_EXIT_IO);
    uint64_t first = ns() - start;
    uint64_t added = stat_value(stats, "pf_fixed") - before;
    CHECK(added == 0);
    regs(vcpu, 0x1000, GPA + length - 4096, 1);
    run(vcpu, state, KVM_EXIT_IO);
    CHECK(stat_value(stats, "pf_fixed") - before == 1);
    regs(vcpu, 0x2000, GPA, 1);
    run(vcpu, state, KVM_EXIT_MMIO);
    CHECK(state->mmio.is_write && state->mmio.phys_addr == GPA && pool[0] == saved);
    regs(vcpu, 0x2000, GPA + length - 4096, 1);
    run(vcpu, state, KVM_EXIT_MMIO);
    CHECK(state->mmio.is_write && pool[length - 4096] == 0x31);
    mem.flags = KVM_MEM_READONLY;
    mem.guest_phys_addr += 0x20000000;
    CHECK(ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem) == -1 && errno == EPERM);
    mem.guest_phys_addr = GPA;
    mem.flags |= KVM_MEM_LOG_DIRTY_PAGES;
    CHECK(!ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem));
    CHECK(!ioctl(vm, SEAL, &seal));
    mem.memory_size = 0;
    CHECK(!ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem));
    mem.memory_size = length;
    mem.flags = 0;
    CHECK(!ioctl(vm, KVM_SET_USER_MEMORY_REGION, &mem));
    regs(vcpu, 0x2000, GPA, 1);
    run(vcpu, state, KVM_EXIT_IO);
    CHECK(pool[0] == 0x5a);
    printf("{\"result\":\"PASS\",\"pages\":%d,\"race\":%s,\"huge\":%s,\"hot_ns\":%llu,"
           "\"seal_ns\":%llu,\"first_ns\":%llu,\"retained_faults\":%llu,"
           "\"new_readonly_faults\":1,\"writes_blocked\":true,\"replay\":true,"
           "\"stale_rejected\":true,\"slot_reuse\":true}\n", pages, race ? "true" : "false", huge ? "true" : "false",
           (unsigned long long)hot, (unsigned long long)seal_ns,
           (unsigned long long)first, (unsigned long long)added);
    return 0;
}
