/* Read fault-around boundaries and anonymous COW across checkpoint sources. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

enum { PAGE = 4096 };
static sigjmp_buf fault_return;
static volatile sig_atomic_t caught;

static void fault(int signal)
{
    caught = signal;
    siglongjmp(fault_return, 1);
}

static void expect_fault(volatile unsigned char *address, int expected)
{
    caught = 0;
    if (!sigsetjmp(fault_return, 1)) {
        volatile unsigned char value = *address;
        (void)value;
        assert(!"access unexpectedly succeeded");
    }
    assert(caught == expected);
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    int fd = atoi(argv[1]);
    struct stat st;
    assert(!fstat(fd, &st) && st.st_size >= 8 * PAGE && !(st.st_size % PAGE));
    size_t size = st.st_size;
    unsigned char *expected = malloc(size);
    assert(expected && pread(fd, expected, size, 0) == (ssize_t)size);
    struct sigaction action = { .sa_handler = fault };
    sigemptyset(&action.sa_mask);
    assert(!sigaction(SIGSEGV, &action, NULL));
    assert(!sigaction(SIGBUS, &action, NULL));

    /* Both guard VMAs and an internal PROT_NONE split must remain inaccessible. */
    unsigned char *region = mmap(NULL, size + 2 * PAGE, PROT_NONE,
        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(region != MAP_FAILED);
    unsigned char *shared = mmap(region + PAGE, size, PROT_READ,
        MAP_SHARED | MAP_FIXED, fd, 0);
    assert(shared == region + PAGE);
    assert(!mprotect(shared + 3 * PAGE, PAGE, PROT_NONE));
    assert(!memcmp(shared, expected, 3 * PAGE));
    assert(!memcmp(shared + 4 * PAGE, expected + 4 * PAGE, size - 4 * PAGE));
    expect_fault(region, SIGSEGV);
    expect_fault(shared + 3 * PAGE, SIGSEGV);
    expect_fault(shared + size, SIGSEGV);
    assert(!mprotect(shared + 3 * PAGE, PAGE, PROT_READ));
    assert(!memcmp(shared, expected, size));

    /* A nearby read fault must keep an already installed anonymous COW PTE. */
    unsigned char *private = mmap(NULL, size, PROT_READ | PROT_WRITE,
        MAP_PRIVATE, fd, 0);
    assert(private != MAP_FAILED);
    unsigned char cow = expected[2 * PAGE + 17] ^ 0x80;
    private[2 * PAGE + 17] = cow;
    assert(!madvise(private, 2 * PAGE, MADV_DONTNEED));
    assert(!madvise(private + 3 * PAGE, size - 3 * PAGE, MADV_DONTNEED));
    assert(!memcmp(private, expected, 2 * PAGE));
    assert(!memcmp(private + 3 * PAGE, expected + 3 * PAGE, size - 3 * PAGE));
    assert(private[2 * PAGE + 17] == cow);
    unsigned char byte;
    assert(pread(fd, &byte, 1, 2 * PAGE + 17) == 1 && byte == expected[2 * PAGE + 17]);

    /* Nonzero file offsets and a VMA extending beyond EOF use file bounds. */
    unsigned char *partial = mmap(NULL, PAGE, PROT_READ, MAP_SHARED, fd, 5 * PAGE);
    assert(partial != MAP_FAILED && !memcmp(partial, expected + 5 * PAGE, PAGE));
    unsigned char *eof = mmap(NULL, 2 * PAGE, PROT_READ, MAP_SHARED, fd, size - PAGE);
    assert(eof != MAP_FAILED && !memcmp(eof, expected + size - PAGE, PAGE));
    expect_fault(eof + PAGE, SIGBUS);
    assert(!munmap(eof, 2 * PAGE));
    assert(!munmap(partial, PAGE));
    assert(!munmap(private, size));
    assert(!munmap(region, size + 2 * PAGE));
    free(expected);
    puts("P16_FAULT_AROUND_PASS vma_bounds protection_split private_cow file_offset eof");
    return 0;
}
