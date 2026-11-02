/* Shared-cache hits, publication races and faulting destinations on A14. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/falloc.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

enum { P = 4096, N = 8, SIZE = P * N };
static unsigned char original[SIZE], expected[SIZE], buffer[SIZE];
static pthread_barrier_t barrier;
static atomic_int published;
static unsigned char *mapping;
static int file;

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
        value += n; left -= n;
    }
    assert(!close(fd));
}
static void trace_shared(void)
{
    char pid[32];
    snprintf(pid, sizeof(pid), "%ld", (long)getpid());
    trace_write("tracing_on", "0");
    trace_write("current_tracer", "nop");
    trace_write("set_ftrace_pid", pid);
    trace_write("set_ftrace_filter", "dax_iomap_rw\nidax_upper_rw\nidax_lookup\nidax_upper_cached_rw\n");
    trace_write("trace", "");
    trace_write("current_tracer", "function");
    trace_write("tracing_on", "1");
    for (int i = 0; i < 64; i++) {
        size_t offset = (i * 5 % N) * P;
        assert(pread(file, buffer, P, offset) == P);
        assert(!memcmp(buffer, expected + offset, P));
    }
    trace_write("tracing_on", "0");
    FILE *f = fopen("/sys/kernel/debug/tracing/trace", "r");
    assert(f);
    char line[512]; unsigned iomap = 0, upper = 0, source = 0, cached = 0;
    while (fgets(line, sizeof(line), f)) {
        iomap += strstr(line, " dax_iomap_rw <-") != NULL;
        upper += strstr(line, " idax_upper_rw <-") != NULL;
        source += strstr(line, " idax_lookup <-") != NULL;
        cached += strstr(line, " idax_upper_cached_rw <-") != NULL;
    }
    fclose(f);
    trace_write("current_tracer", "nop");
    trace_write("set_ftrace_pid", "");
    trace_write("set_ftrace_filter", "");
    printf("P06_TRACE {\"operations\":64,\"iomap_calls\":%u,\"upper_dispatch\":%u,\"source_lookup\":%u,\"cached_calls\":%u}\n",
           iomap, upper, source, cached);
    assert(cached == 64 && iomap == 0 && upper == 0 && source == 0);
}
static void wait_barrier(void)
{
    int result = pthread_barrier_wait(&barrier);
    assert(result == 0 || result == PTHREAD_BARRIER_SERIAL_THREAD);
}
static void *writer(void *unused)
{
    (void)unused;
    for (int page = 0; page < N; page++) {
        unsigned char value = expected[page * P + 17] ^ 0x80;
        wait_barrier();
        if (page < N / 2)
            mapping[page * P + 17] = value;
        else
            assert(pwrite(file, &value, 1, page * P + 17) == 1);
        atomic_store_explicit(&published, page + 1, memory_order_release);
        wait_barrier();
    }
    return NULL;
}
static void check(void)
{
    assert(pread(file, buffer, SIZE, 0) == SIZE);
    assert(!memcmp(buffer, expected, SIZE));
}
int main(int argc, char **argv)
{
    assert(argc == 2);
    char path[512];
    snprintf(path, sizeof(path), "%s/dir/payload", argv[1]);
    file = open(path, O_RDWR);
    struct stat st;
    assert(file >= 0 && !fstat(file, &st) && st.st_size == SIZE);
    assert(pread(file, original, SIZE, 0) == SIZE);
    memcpy(expected, original, SIZE);
    check();
    trace_shared();

    /* Short copies across a coalesced shared range must return the prefix. */
    unsigned char *user = mmap(NULL, 2 * P, PROT_READ | PROT_WRITE,
                               MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(user != MAP_FAILED);
    memset(user, 0, P);
    assert(!mprotect(user + P, P, PROT_NONE));
    assert(pread(file, user, 2 * P, 0) == P);
    assert(!memcmp(user, expected, P));
    assert(!munmap(user, 2 * P));
    /* The same page's destination write-fault must be allowed to publish COW
     * while the immutable source chosen by this pread remains readable. */
    mapping = mmap(NULL, SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, file, 0);
    assert(mapping != MAP_FAILED);
    assert(pread(file, mapping, P, 0) == P);
    check();
    assert(!pthread_barrier_init(&barrier, NULL, 2));
    pthread_t thread;
    assert(!pthread_create(&thread, NULL, writer, NULL));
    unsigned reads = 0;
    for (int page = 0; page < N; page++) {
        unsigned char old = expected[page * P + 17], fresh = old ^ 0x80;
        wait_barrier();
        do {
            assert(pread(file, buffer, P, page * P) == P);
            assert(buffer[17] == old || buffer[17] == fresh);
            buffer[17] = old;
            assert(!memcmp(buffer, expected + page * P, P));
            reads++;
        } while (atomic_load_explicit(&published, memory_order_acquire) < page + 1);
        expected[page * P + 17] = fresh;
        /* This syscall starts after the write completed: old bytes forbidden. */
        check();
        wait_barrier();
    }
    assert(!pthread_join(thread, NULL));
    assert(!pthread_barrier_destroy(&barrier));
    assert(!munmap(mapping, SIZE));
    /* File layouts can change while logical slots continue to exist. */
    assert(!fallocate(file, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, 6 * P, P));
    memset(expected + 6 * P, 0, P); check();
    assert(!ftruncate(file, 5 * P + 31));
    assert(!ftruncate(file, SIZE));
    memset(expected + 5 * P + 31, 0, SIZE - (5 * P + 31)); check();
    assert(pwrite(file, original, SIZE, 0) == SIZE);
    memcpy(expected, original, SIZE);
    assert(!fsync(file)); check();
    assert(!close(file));
    printf("P06_SHARED_PASS race_reads=%u mmap_and_pwrite_publication same_page_fault short_copy layout_change\n", reads);
    return 0;
}
