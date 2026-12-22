// SPDX-License-Identifier: GPL-2.0-only
// x86-64 Linux, standard KVM. Change slots only with all vCPUs stopped.
// The block table is simulated in memory. No Linux guest, ext4 or DMA here.
#define _GNU_SOURCE
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/kvm.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

enum { PAGE = 4096, DATA = 2 * PAGE, WORD = 0x4b31, OTHER = 0xd782, RECYCLED = 0xb7a6 };

struct machine {
    int vm, cpu;
    struct kvm_run *run;
    uint8_t *code;
};

static int kvm;
static size_t run_bytes;

static void require(int ok, const char *what)
{
    if (!ok)
        errx(1, "%s", what);
}

static int checked(int rc, const char *what)
{
    if (rc < 0)
        err(1, "%s", what);
    return rc;
}

static void *mapping(int fd, off_t offset, int flags, int prot, size_t size)
{
    void *p = mmap(NULL, size, prot, flags, fd, offset);
    if (p == MAP_FAILED)
        err(1, "mmap");
    return p;
}

static void slot(struct machine *m, unsigned id, void *p, int readonly)
{
    struct kvm_userspace_memory_region region = {
        .slot = id, .guest_phys_addr = id ? DATA : 0,
        .memory_size = p ? PAGE : 0, .userspace_addr = (uintptr_t)p,
        .flags = readonly ? KVM_MEM_READONLY : 0,
    };
    checked(ioctl(m->vm, KVM_SET_USER_MEMORY_REGION, &region), "set slot");
}

static struct machine start(void)
{
    struct machine m;
    struct kvm_sregs s;
    m.vm = checked(ioctl(kvm, KVM_CREATE_VM, 0), "create VM");
    checked(ioctl(m.vm, KVM_SET_TSS_ADDR, 0xfffbd000UL), "TSS");
    m.code = mapping(-1, 0, MAP_PRIVATE | MAP_ANONYMOUS, PROT_READ | PROT_WRITE, PAGE);
    slot(&m, 0, m.code, 0);
    m.cpu = checked(ioctl(m.vm, KVM_CREATE_VCPU, 0), "create vCPU");
    m.run = mapping(m.cpu, 0, MAP_SHARED, PROT_READ | PROT_WRITE, run_bytes);
    checked(ioctl(m.cpu, KVM_GET_SREGS, &s), "get segments");
    s.cs.selector = s.cs.base = 0;
    s.ds.selector = s.ds.base = 0;
    s.es.selector = s.es.base = 0;
    checked(ioctl(m.cpu, KVM_SET_SREGS, &s), "set real mode");
    return m;
}

static void stop(struct machine *m)
{
    checked(munmap(m->run, run_bytes), "unmap run");
    checked(close(m->cpu), "close vCPU");
    checked(close(m->vm), "close VM");
    checked(munmap(m->code, PAGE), "unmap code");
}

enum action { FILL, VERIFY, TRY_WRITE };

static void guest(struct machine *m, enum action action, uint16_t word)
{
    // Real mode. REP STOSW fills, REPE SCASW verifies, MOV [DI],AX
    // attempts one store through a read-only slot. Each ends in HLT.
    const uint8_t insns[] = {
        0xf3, 0xab, 0xf4,  0xf3, 0xaf, 0xf4,  0x89, 0x05, 0xf4,
    };
    struct kvm_regs r = {
        .rip = 3 * action, .rflags = 2, .rax = word, .rdi = DATA, .rcx = PAGE / 2,
    };
    memcpy(m->code, insns, sizeof(insns));
    checked(ioctl(m->cpu, KVM_SET_REGS, &r), "set registers");
    checked(ioctl(m->cpu, KVM_RUN, 0), "run");
    if (action == TRY_WRITE) {
        require(m->run->exit_reason == KVM_EXIT_MMIO && m->run->mmio.is_write &&
                m->run->mmio.phys_addr == DATA && m->run->mmio.len == sizeof(word) &&
                !memcmp(m->run->mmio.data, &word, sizeof(word)), "expected trapped write");
        // Reject the store by discarding its payload. Complete MMIO before
        // changing the mapping. KVM does not automatically retry this store.
        checked(ioctl(m->cpu, KVM_RUN, 0), "finish trapped store");
    }
    require(m->run->exit_reason == KVM_EXIT_HLT, "guest did not halt");
    checked(ioctl(m->cpu, KVM_GET_REGS, &r), "get registers");
    if (action != TRY_WRITE)
        require(!r.rcx && r.rdi == DATA + PAGE, "incomplete guest access");
    if (action == VERIFY)
        require(r.rflags & (1U << 6), "guest read mismatch");
}

struct binding {
    int reader;
    unsigned block;
    dev_t dev;
    ino_t ino;
    off_t offset;
};

static int matches(int fd, const struct binding *b, unsigned block)
{
    struct stat s;
    checked(fstat(fd, &s), "stat layer");
    return b->block == block && s.st_dev == b->dev && s.st_ino == b->ino &&
           b->offset + PAGE <= s.st_size;
}

static void *attach_readonly(struct machine *m, const struct binding *b, unsigned block)
{
    require(matches(b->reader, b, block), "wrong block binding");
    void *p = mapping(b->reader, b->offset, MAP_SHARED, PROT_READ, PAGE);
    slot(m, 1, p, 1);
    return p;
}

static void detach(struct machine *m, void *p)
{
    slot(m, 1, NULL, 0);
    checked(munmap(p, PAGE), "unmap data");
}

// The caller explicitly requests a full-page overwrite. No copy-up of old
// bytes is needed. A partial write would require preserving untouched bytes.
static struct binding publish_full(struct machine *m, unsigned block, off_t offset,
                                   uint16_t word)
{
    char path[] = "/data/idax-inplace-XXXXXX";
    struct stat s;
    int writer = checked(mkstemp(path), "create upper");
    int layer = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    int saved = errno;
    checked(unlink(path), "unlink upper");
    errno = saved;
    checked(layer, "open layer");
    checked(ftruncate(writer, offset + PAGE), "reserve upper");
    checked(fstat(writer, &s), "stat upper");
    void *p = mapping(writer, offset, MAP_SHARED, PROT_READ | PROT_WRITE, PAGE);
    slot(m, 1, p, 0);
    guest(m, FILL, word);
    guest(m, VERIFY, word);
    detach(m, p);
    checked(fdatasync(writer), "sync upper");
    checked(close(writer), "close upper writer");
    return (struct binding){ .reader = layer, .block = block, .dev = s.st_dev,
                             .ino = s.st_ino, .offset = offset };
}

static void reuse_and_stop(struct machine *m)
{
    void *p = mapping(-1, 0, MAP_PRIVATE | MAP_ANONYMOUS, PROT_READ | PROT_WRITE, PAGE);
    slot(m, 1, p, 0);
    guest(m, FILL, RECYCLED);
    guest(m, VERIFY, RECYCLED);
    detach(m, p);
    stop(m);
}

static void check_and_close(const struct binding *b, uint16_t expected)
{
    uint16_t words[PAGE / 2];
    require(pread(b->reader, words, PAGE, b->offset) == PAGE, "read layer");
    for (size_t i = 0; i < PAGE / 2; ++i)
        require(words[i] == expected, "layer changed");
    checked(close(b->reader), "close layer");
}

int main(void)
{
    require(sysconf(_SC_PAGESIZE) == PAGE, "need 4 KiB pages");
    kvm = checked(open("/dev/kvm", O_RDWR | O_CLOEXEC), "open KVM");
    require(ioctl(kvm, KVM_GET_API_VERSION, 0) == KVM_API_VERSION &&
            ioctl(kvm, KVM_CHECK_EXTENSION, KVM_CAP_READONLY_MEM) > 0, "KVM capabilities");
    run_bytes = checked(ioctl(kvm, KVM_GET_VCPU_MMAP_SIZE, 0), "run size");
    struct machine parent = start();
    const struct binding old = publish_full(&parent, 7, PAGE, WORD);
    reuse_and_stop(&parent);

    struct machine left = start(), right = start();
    void *l = attach_readonly(&left, &old, 7);
    void *r = attach_readonly(&right, &old, 7);
    guest(&left, VERIFY, WORD);
    guest(&right, VERIFY, WORD);
    guest(&left, TRY_WRITE, OTHER);
    guest(&left, VERIFY, WORD);
    detach(&left, l);

    // Explicit new write, not an automatic retry of the rejected MMIO store.
    const struct binding next = publish_full(&left, 7, 2 * PAGE, OTHER);
    require(!matches(next.reader, &old, 7) && !matches(old.reader, &old, 8),
            "accepted stale layer or wrong block");
    guest(&right, VERIFY, WORD);
    reuse_and_stop(&left);

    struct machine grandchild = start();
    void *g = attach_readonly(&grandchild, &next, 7);
    guest(&grandchild, VERIFY, OTHER);
    guest(&right, VERIFY, WORD);
    detach(&grandchild, g);
    detach(&right, r);
    stop(&grandchild);
    stop(&right);
    check_and_close(&old, WORD);
    check_and_close(&next, OTHER);
    checked(close(kvm), "close KVM");
    puts("PASS page=4096 file_layers=2 writer_exits=2 gpa_reuses=2 trapped_store=1 "
         "wrong_binding_rejected=1 sibling_old=1 grandchild_new=1");
    return 0;
}
