/* Focused cache/layout and faulting-user-buffer regression tests. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/falloc.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/uio.h>
#include <unistd.h>

enum { P = 4096, N = 16, SIZE = P * N };
static unsigned char expected[SIZE], actual[SIZE];
static void check(int fd)
{
    assert(pread(fd, actual, SIZE, 0) == SIZE);
    assert(!memcmp(actual, expected, SIZE));
}
static void trace_write(const char *name, const char *value)
{
    char path[256];
    snprintf(path, sizeof(path), "/sys/kernel/debug/tracing/%s", name);
    int fd = open(path, O_WRONLY | O_TRUNC);
    if (fd < 0) { perror(path); abort(); }
    size_t left = strlen(value);
    while (left) {
        ssize_t n = write(fd, value, left);
        if (n <= 0) { perror(path); abort(); }
        value += n;
        left -= n;
    }
    assert(!close(fd));
}
static void trace_cached(int fd)
{
    /* Trace after warming; this is not a timing sample. Count actual entries
     * into iomap/upper dispatch, with tracing restricted to this process. */
    char pid[32];
    snprintf(pid, sizeof(pid), "%ld", (long)getpid());
    trace_write("tracing_on", "0");
    trace_write("current_tracer", "nop");
    trace_write("set_ftrace_pid", pid);
    trace_write("set_ftrace_filter", "dax_iomap_rw\nidax_upper_rw\nidax_upper_cached_rw\n");
    trace_write("trace", "");
    trace_write("current_tracer", "function");
    trace_write("tracing_on", "1");
    for (int i = 0; i < 32; i++) {
        assert(pread(fd, actual, P, 0) == P);
        assert(pwrite(fd, actual, P, 0) == P);
    }
    trace_write("tracing_on", "0");
    FILE *f = fopen("/sys/kernel/debug/tracing/trace", "r");
    assert(f);
    char line[512]; unsigned iomap = 0, upper = 0, cached = 0;
    while (fgets(line, sizeof(line), f)) {
        iomap += strstr(line, " dax_iomap_rw <-") != NULL;
        upper += strstr(line, " idax_upper_rw <-") != NULL;
        cached += strstr(line, " idax_upper_cached_rw <-") != NULL;
    }
    fclose(f);
    trace_write("current_tracer", "nop");
    trace_write("set_ftrace_pid", "");
    trace_write("set_ftrace_filter", "");
    printf("P05_TRACE {\"operations\":64,\"iomap_calls\":%u,\"upper_dispatch\":%u,\"cached_calls\":%u}\n",
           iomap, upper, cached);
    assert(cached == 64 && iomap == 0 && upper == 0);
}
int main(int argc, char **argv)
{
    assert(argc == 2 || argc == 3);
    char path[512];
    snprintf(path, sizeof(path), "%s/p05-correctness", argv[1]);
    int fd = open(path, O_CREAT | O_TRUNC | O_RDWR, 0600);
    assert(fd >= 0);
    for (unsigned i = 0; i < SIZE; i++) expected[i] = (i * 17 + i / P) % 251;
    assert(pwrite(fd, expected, SIZE, 0) == SIZE);
    check(fd); check(fd);
    if (argc == 3) trace_cached(fd);
    unsigned char a[37], b[P + 13], c[71];
    memset(a, 0x31, sizeof(a)); memset(b, 0x42, sizeof(b)); memset(c, 0x53, sizeof(c));
    struct iovec vec[] = {{a, sizeof(a)}, {b, sizeof(b)}, {c, sizeof(c)}};
    off_t pos = P - 19;
    assert(pwritev(fd, vec, 3, pos) == (ssize_t)(sizeof(a) + sizeof(b) + sizeof(c)));
    memcpy(expected + pos, a, sizeof(a)); pos += sizeof(a);
    memcpy(expected + pos, b, sizeof(b)); pos += sizeof(b);
    memcpy(expected + pos, c, sizeof(c));
    check(fd);
    memset(a, 0, sizeof(a)); memset(b, 0, sizeof(b)); memset(c, 0, sizeof(c));
    assert(preadv(fd, vec, 3, P - 19) == (ssize_t)(sizeof(a) + sizeof(b) + sizeof(c)));
    assert(!memcmp(a, expected + P - 19, sizeof(a)));
    assert(!memcmp(b, expected + P - 19 + sizeof(a), sizeof(b)));
    assert(!memcmp(c, expected + P - 19 + sizeof(a) + sizeof(b), sizeof(c)));
    unsigned char *user = mmap(NULL, 2 * P, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(user != MAP_FAILED);
    memset(user, 0x67, P);
    assert(!mprotect(user + P, P, PROT_NONE));
    assert(pwrite(fd, user, 2 * P, 0) == P);
    memset(expected, 0x67, P);
    check(fd);
    assert(pread(fd, user, 2 * P, 0) == P);
    assert(!memcmp(user, expected, P));
    errno = 0; assert(pwrite(fd, user + P, P, 0) == -1 && errno == EFAULT);
    check(fd);
    assert(!mprotect(user + P, P, PROT_READ | PROT_WRITE));
    assert(!madvise(user, 2 * P, MADV_DONTNEED));
    assert(pwrite(fd, user, 2 * P, 3 * P) == 2 * P); /* source faults to zero */
    memset(expected + 3 * P, 0, 2 * P);
    check(fd);
    assert(!madvise(user, 2 * P, MADV_DONTNEED));
    assert(pread(fd, user, 2 * P, 0) == 2 * P); /* destination faults */
    assert(!memcmp(user, expected, 2 * P));
    assert(!munmap(user, 2 * P));

    unsigned char *map = mmap(NULL, SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    assert(map != MAP_FAILED);
    assert(!madvise(map, SIZE, MADV_DONTNEED));
    assert(pwrite(fd, map + 6 * P, P, 8 * P) == P);
    memcpy(expected + 8 * P, expected + 6 * P, P);
    /* Physical overlap through two virtual aliases requires a snapshot. */
    assert(pwrite(fd, map + 6 * P, P - 37, 6 * P + 37) == P - 37);
    memmove(expected + 6 * P + 37, expected + 6 * P, P - 37);
    check(fd);
    assert(!madvise(map, SIZE, MADV_DONTNEED));
    assert(pread(fd, map + 9 * P, P, 6 * P) == P);
    memcpy(expected + 9 * P, expected + 6 * P, P);
    check(fd);
    assert(!munmap(map, SIZE));

    assert(!fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, 2 * P, 2 * P));
    memset(expected + 2 * P, 0, 2 * P); check(fd);
    memset(actual, 0x79, P);
    assert(pwrite(fd, actual, P, 2 * P) == P);
    memset(expected + 2 * P, 0x79, P); check(fd);
    assert(!ftruncate(fd, 5 * P + 113));
    assert(!ftruncate(fd, SIZE));
    memset(expected + 5 * P + 113, 0, SIZE - (5 * P + 113)); check(fd);
    memset(actual, 0x88, P);
    assert(pwrite(fd, actual, P, 12 * P) == P);
    memset(expected + 12 * P, 0x88, P); check(fd);
    assert(pread(fd, actual, P, SIZE - 31) == 31);
    assert(!memcmp(actual, expected + SIZE - 31, 31));
    assert(pread(fd, actual, P, SIZE) == 0);
    assert(!fsync(fd)); check(fd);
    assert(!close(fd)); assert(!unlink(path));
    puts("P05_CORRECTNESS_PASS iovec short-copy EFAULT demand-fault same-inode overlap punch truncate EOF fsync");
    return 0;
}
