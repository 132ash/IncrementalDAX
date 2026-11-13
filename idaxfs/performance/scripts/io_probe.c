/* Deterministic ordinary file IO, byte readback, and per-operation latency. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

static pthread_barrier_t barrier;
static const char *path, *operation;
static size_t size, count, threads, sync_every, random_io;
static const size_t capacity = 256UL << 20;
struct worker { size_t lane; uint64_t *latency; uint64_t *sync_latency, sync_ns, started, finished, io_ns;
    struct rusage before, after; size_t syncs; };
static uint64_t ns(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC_RAW, &t)) abort();
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
static void fail(const char *what) { perror(what); exit(1); }
static void *run(void *arg) {
    struct worker *w = arg;
    if (getenv("IDAX_PROBE_PIN")) {
        cpu_set_t cpus; CPU_ZERO(&cpus); CPU_SET(w->lane, &cpus);
        int err = pthread_setaffinity_np(pthread_self(), sizeof(cpus), &cpus);
        if (err) { errno = err; fail("thread affinity"); }
    }
    int fd = open(path, O_RDWR);
    if (fd < 0) fail("open");
    char *buffer = malloc(size);
    if (!buffer) fail("malloc");
    memset(buffer, 'Q', size);
    size_t blocks = capacity / threads / size;
    /* Materialize output pages before timing as well as the application buffer. */
    for (size_t i = 0; i < count; ++i) ((volatile uint64_t *)w->latency)[i] = 0;
    size_t nsync = (sync_every ? count / sync_every : 0) + 1;
    for (size_t i = 0; i < nsync; ++i) ((volatile uint64_t *)w->sync_latency)[i] = 0;
    pthread_barrier_wait(&barrier);
    getrusage(RUSAGE_THREAD, &w->before);
    w->started = ns();
    for (size_t i = 0; i < count; ++i) {
        off_t offset = (w->lane * blocks + (random_io ? i * 104729 : i) % blocks) * size;
        uint64_t start = ns();
        ssize_t done = operation[0] == 'w' ? pwrite(fd, buffer, size, offset) : pread(fd, buffer, size, offset);
        if (done != (ssize_t)size) fail("short IO");
        w->latency[i] = ns() - start;
        w->io_ns += w->latency[i];
        if (sync_every && (i + 1) % sync_every == 0) {
            start = ns();
            if (fsync(fd)) fail("fsync");
            w->sync_latency[w->syncs] = ns() - start;
            w->sync_ns += w->sync_latency[w->syncs++];
        }
    }
    if (operation[0] == 'w') {
        uint64_t start = ns();
        if (fsync(fd)) fail("final fsync");
        w->sync_latency[w->syncs] = ns() - start;
        w->sync_ns += w->sync_latency[w->syncs++];
    }
    w->finished = ns();
    getrusage(RUSAGE_THREAD, &w->after);
    free(buffer);
    close(fd);
    return NULL;
}
static int compare(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}
int main(int argc, char **argv) {
    if (argc != 8) { fprintf(stderr, "PATH read|write SIZE COUNT THREADS SYNC_EVERY RANDOM\n"); return 2; }
    path = argv[1]; operation = argv[2]; size = strtoul(argv[3], NULL, 10);
    count = strtoul(argv[4], NULL, 10); threads = strtoul(argv[5], NULL, 10);
    sync_every = strtoul(argv[6], NULL, 10); random_io = strtoul(argv[7], NULL, 10);
    if (!size || size > (4 << 20) || size % 4096 || !count || count > 1000000 ||
        !threads || threads > 4 || (strcmp(operation, "read") && strcmp(operation, "write"))) return 2;
    uint64_t *latency = calloc(count * threads, sizeof(*latency));
    size_t sync_capacity = (sync_every ? count / sync_every : 0) + 1;
    uint64_t *sync_latency = calloc(sync_capacity * threads, sizeof(*sync_latency));
    struct worker workers[4] = {0}; pthread_t tids[4];
    if (!latency || !sync_latency || pthread_barrier_init(&barrier, NULL, threads + 1)) fail("setup");

    for (size_t i = 0; i < threads; ++i) {
        workers[i].lane = i; workers[i].latency = latency + count * i;
        workers[i].sync_latency = sync_latency + sync_capacity * i;
        if (pthread_create(&tids[i], NULL, run, &workers[i])) fail("pthread_create");
    }
    pthread_barrier_wait(&barrier);
    for (size_t i = 0; i < threads; ++i) if (pthread_join(tids[i], NULL)) fail("pthread_join");
    uint64_t first = UINT64_MAX, last = 0;
    for (size_t i = 0; i < threads; ++i) {
        if (workers[i].started < first) first = workers[i].started;
        if (workers[i].finished > last) last = workers[i].finished;
    }
    uint64_t elapsed = last - first;
    uint64_t sync_ns = 0; size_t syncs = 0, n = count * threads;
    for (size_t i = 0; i < threads; ++i) { sync_ns += workers[i].sync_ns;
        memmove(sync_latency + syncs, workers[i].sync_latency, workers[i].syncs * sizeof(uint64_t));
        syncs += workers[i].syncs; }
    qsort(latency, n, sizeof(*latency), compare);
    qsort(sync_latency, syncs, sizeof(*sync_latency), compare);
    double cpu = 0;
    uint64_t io_ns = 0; long minor = 0, major = 0, voluntary = 0, involuntary = 0;
    for (size_t i = 0; i < threads; ++i) {
        struct rusage *a = &workers[i].before, *b = &workers[i].after;
        cpu += (b->ru_utime.tv_sec + b->ru_stime.tv_sec - a->ru_utime.tv_sec - a->ru_stime.tv_sec) * 1e6
            + b->ru_utime.tv_usec + b->ru_stime.tv_usec - a->ru_utime.tv_usec - a->ru_stime.tv_usec;
        io_ns += workers[i].io_ns;
        minor += b->ru_minflt - a->ru_minflt; major += b->ru_majflt - a->ru_majflt;
        voluntary += b->ru_nvcsw - a->ru_nvcsw; involuntary += b->ru_nivcsw - a->ru_nivcsw;
    }
    /* Verify the entire fixed working set after timing, one bounded buffer. */
    int fd = open(path, O_RDONLY); char *buffer = malloc(1 << 20), *expected = malloc(1 << 20);
    if (fd < 0 || !buffer || !expected) fail("verification setup");
    memset(expected, 'Q', 1 << 20);
    for (size_t off = 0; off < capacity; off += 1 << 20)
        if (pread(fd, buffer, 1 << 20, off) != 1 << 20 || memcmp(buffer, expected, 1 << 20)) {
            fprintf(stderr, "byte verification failed at %zu\n", off); return 1;
        }
    printf("{\"operations\":%zu,\"logical_bytes\":%zu,\"elapsed_ns\":%llu,\"cpu_us\":%.0f,"
           "\"p50_ns\":%llu,\"p95_ns\":%llu,\"p99_ns\":%llu,\"max_ns\":%llu,"
           "\"io_ns\":%llu,\"minor_faults\":%ld,\"major_faults\":%ld,\"voluntary_switches\":%ld,\"involuntary_switches\":%ld,"
           "\"sync_p50_ns\":%llu,\"sync_p95_ns\":%llu,\"sync_p99_ns\":%llu,\"sync_max_ns\":%llu,\"sync_calls\":%zu,\"sync_ns\":%llu,\"byte_readback\":\"PASS\"}\n", n, n * size,
           (unsigned long long)elapsed, cpu, (unsigned long long)latency[n / 2],
           (unsigned long long)latency[(n - 1) * 95 / 100], (unsigned long long)latency[(n - 1) * 99 / 100],
           (unsigned long long)latency[n - 1], (unsigned long long)io_ns, minor, major, voluntary, involuntary,
           (unsigned long long)(syncs ? sync_latency[syncs / 2] : 0),
           (unsigned long long)(syncs ? sync_latency[(syncs - 1) * 95 / 100] : 0),
           (unsigned long long)(syncs ? sync_latency[(syncs - 1) * 99 / 100] : 0),
           (unsigned long long)(syncs ? sync_latency[syncs - 1] : 0), syncs, (unsigned long long)sync_ns);
    close(fd); free(buffer); free(expected); free(latency); free(sync_latency); pthread_barrier_destroy(&barrier);
    return 0;
}
