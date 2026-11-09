/* Timed read requests: page tokens in the loop, full data before/after timing. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>
#include "uapi.h"
#include "io_boundary.h"
#ifdef P11_PROFILE
#include "profile.h"
#endif

enum { PAGE = 4096, MAX_THREADS = 32, MAX_FILES = 8, SAMPLES = 131072, SAMPLE_EVERY = 256 };
static int fds[MAX_FILES], files, cpus, control = -1, view;
static unsigned pages, version, initial_zero_pages, window_kib;
static double seconds;
static pthread_barrier_t gate;
struct access_stats {
    uint32_t id, reserved;
    uint64_t read_bytes, cached_calls, upper_read_locks, range_read_locks, page_locks,
             private_pages, shared_bytes, copy_calls, snapshot_bytes, nofault_short;
};
static int access_supported;
static struct access_stats access_stats(void) {
    struct access_stats s = {.id=view};
    if (control < 0) return s;
    if (ioctl(control, _IOWR('I',17,struct access_stats), &s)) {
        assert(errno == ENOTTY || errno == EINVAL); return (struct access_stats){0};
    }
    access_supported = 1; return s;
}
static double now(void) { struct timespec t; assert(!clock_gettime(CLOCK_MONOTONIC, &t)); return t.tv_sec + t.tv_nsec * 1e-9; }
static uint64_t token(unsigned file, unsigned page) {
    if (!version && page < initial_zero_pages) return 0;
    return (UINT64_C(0xA5)<<56) | ((uint64_t)file<<48) | ((uint64_t)page<<24) | version;
}
static void barrier(void) { int r = pthread_barrier_wait(&gate); assert(!r || r == PTHREAD_BARRIER_SERIAL_THREAD); }
static void full_verify(void) {
    uint64_t buf[16 * PAGE / 8];
    for (int f = 0; f < files; f++) for (unsigned p = 0; p < pages; p += 16) {
        assert(pread(fds[f], buf, sizeof(buf), (off_t)p * PAGE) == sizeof(buf));
        for (unsigned j = 0; j < 16; j++) for (unsigned w = 0; w < PAGE / 8; w++) assert(buf[j*PAGE/8+w] == token(f, p+j));
    }
}
static void initialize(void) {
    uint64_t buf[16 * PAGE / 8]; version = 1;
    for (int f = 0; f < files; f++) {
        for (unsigned p = 0; p < pages; p += 16) {
            for (unsigned j = 0; j < 16; j++) for (unsigned w = 0; w < PAGE/8; w++) buf[j*PAGE/8+w] = token(f, p+j);
            assert(pwrite(fds[f], buf, sizeof(buf), (off_t)p*PAGE) == sizeof(buf));
        }
        assert(!fsync(fds[f]));
    }
}
struct worker { unsigned id, threads, bytes, layout, samples; uint64_t operations; double *latency; };
static void save_sample(struct worker *w, uint64_t seen, double latency) {
    if (w->samples < SAMPLES) w->latency[w->samples++] = latency;
    else {
        uint64_t mixed = seen * UINT64_C(0x9e3779b97f4a7c15);
        mixed ^= mixed >> 30; mixed *= UINT64_C(0xbf58476d1ce4e5b9);
        mixed ^= mixed >> 27; mixed *= UINT64_C(0x94d049bb133111eb);
        mixed ^= mixed >> 31;
        uint64_t slot = mixed % seen;
        if (slot < SAMPLES) w->latency[slot] = latency;
    }
}
static void *worker(void *arg) {
    struct worker *w = arg; cpu_set_t set; CPU_ZERO(&set); CPU_SET(w->id % cpus, &set);
    assert(!pthread_setaffinity_np(pthread_self(), sizeof(set), &set));
    uint64_t *buf = malloc(w->bytes); assert(buf); memset(buf, 0, w->bytes);
    unsigned f = w->layout == 2 ? w->id % files : 0, count = w->bytes / PAGE;
    unsigned units = pages / count, first = 0;
    if (w->layout == 1) { units /= w->threads; first = w->id * units; }
    if (window_kib) {
        unsigned requested = window_kib * 1024U / w->bytes;
        assert(requested && requested <= units);
        units = requested;
        if (w->layout == 1) first = w->id * units;
    }
    assert(units);
    /* Populate the destination and warm this lane before the timed barrier. */
    double until = now() + 0.25;
    for (unsigned i = 0; now() < until; i++) assert(pread(fds[f], buf, w->bytes, (off_t)(first+i%units)*w->bytes) == (ssize_t)w->bytes);
    barrier(); barrier();
    double deadline = now() + seconds;
    for (uint64_t i = 0; ; i++) {
        unsigned unit = (w->bytes == PAGE ? i * 37 : i) % units, page = (first + unit) * count;
        int sample = !(i % SAMPLE_EVERY);
        double start = sample ? now() : 0;
        assert(pread(fds[f], buf, w->bytes, (off_t)page * PAGE) == (ssize_t)w->bytes);
        if (sample) save_sample(w, i / SAMPLE_EVERY + 1, (now() - start) * 1e6);
        for (unsigned j = 0; j < count; j++) {
            uint64_t value = token(f, page + j);
            assert(buf[j*PAGE/8] == value && buf[(j+1)*PAGE/8-1] == value);
        }
        w->operations++;
        if (!(i % 64) && now() >= deadline) break;
    }
    free(buf); return NULL;
}
static int compare(const void *a, const void *b) { double x = *(const double *)a, y = *(const double *)b; return (x > y) - (x < y); }
static double tvsec(struct timeval t) { return t.tv_sec + t.tv_usec * 1e-6; }
static void stats(const char *stage) {
    if (control < 0) return;
    struct idax_cache_stats s = { .id = view };
    assert(!ioctl(control, IDAX_CACHE_STATS, &s));
    printf("{\"test\":\"cache_stats\",\"stage\":\"%s\",\"resident_pages\":%llu,\"resident_limit\":%llu,\"peak_resident_pages\":%llu,\"mmap_retained_pages\":%llu,\"evictions\":%llu,\"reloads\":%llu}\n", stage,
           (unsigned long long)s.resident_pages, (unsigned long long)s.resident_limit,
           (unsigned long long)s.peak_resident_pages, (unsigned long long)s.mmap_retained_pages,
           (unsigned long long)s.evictions, (unsigned long long)s.reloads);
    assert(s.resident_pages <= s.resident_limit);
}
static void bench(unsigned threads, unsigned bytes, unsigned layout) {
    pthread_t ids[MAX_THREADS]; struct worker ws[MAX_THREADS] = {0};
    assert(threads && threads <= MAX_THREADS && bytes >= PAGE && bytes <= (1U<<20) && !(bytes % PAGE));
    assert(!pthread_barrier_init(&gate, NULL, threads + 1));
    for (unsigned t = 0; t < threads; t++) {
        ws[t] = (struct worker){.id=t,.threads=threads,.bytes=bytes,.layout=layout};
        ws[t].latency = malloc(SAMPLES * sizeof(double)); assert(ws[t].latency);
        assert(!pthread_create(&ids[t], NULL, worker, &ws[t]));
    }
    barrier(); struct access_stats access_before = access_stats();
    io_boundary("begin", version ? "private_read" : "shared_read", threads, bytes);
#ifdef P11_PROFILE
    p11_profile_start(version ? "private_read" : "shared_read", threads, bytes);
#endif
    struct rusage before, after; assert(!getrusage(RUSAGE_SELF, &before)); double start = now(); barrier();
    for (unsigned t = 0; t < threads; t++) assert(!pthread_join(ids[t], NULL));
    double elapsed = now() - start; assert(!getrusage(RUSAGE_SELF, &after)); assert(!pthread_barrier_destroy(&gate));
    io_boundary("end", version ? "private_read" : "shared_read", threads, bytes);
#ifdef P11_PROFILE
    p11_profile_stop();
#endif
    struct access_stats access_after = access_stats();
    unsigned samples = 0; uint64_t operations = 0;
    for (unsigned t = 0; t < threads; t++) { samples += ws[t].samples; operations += ws[t].operations; }
    double *latency = malloc(samples * sizeof(double)); assert(latency);
    unsigned at = 0;
    for (unsigned t = 0; t < threads; t++) { memcpy(latency + at, ws[t].latency, ws[t].samples * sizeof(double)); at += ws[t].samples; free(ws[t].latency); }
    qsort(latency, samples, sizeof(double), compare);
    double user = tvsec(after.ru_utime) - tvsec(before.ru_utime), sys = tvsec(after.ru_stime) - tvsec(before.ru_stime);
    printf("{\"test\":\"%s_read\",\"threads\":%u,\"io_bytes\":%u,\"layout\":\"%s\",\"operations\":%llu,\"bytes\":%llu,\"seconds\":%.6f,\"iops\":%.3f,\"mib_s\":%.3f,\"p50_us\":%.3f,\"p95_us\":%.3f,\"p99_us\":%.3f,\"samples\":%u,\"user_seconds\":%.6f,\"sys_seconds\":%.6f,\"cpu_ns_per_byte\":%.6f,\"validation_words_per_page\":2,\"verified\":true}\n",
           version ? "private" : "shared", threads, bytes, (const char*[]){"same","disjoint","many"}[layout],
           (unsigned long long)operations, (unsigned long long)operations*bytes, elapsed, operations/elapsed,
           (double)operations*bytes/(1<<20)/elapsed, latency[samples/2], latency[samples*95/100], latency[samples*99/100], samples,
           user, sys, (user+sys)*1e9/operations/bytes);
    free(latency); fflush(stdout);
    if (access_supported) {
        printf("{\"test\":\"access_stats\",\"source\":\"%s\",\"threads\":%u,\"io_bytes\":%u,\"layout\":\"%s\",\"operations\":%llu,\"read_bytes\":%llu,\"cached_calls\":%llu,\"upper_read_locks\":%llu,\"range_read_locks\":%llu,\"page_locks\":%llu,\"private_pages\":%llu,\"shared_bytes\":%llu,\"copy_calls\":%llu,\"snapshot_bytes\":%llu,\"nofault_short\":%llu}\n",
               version ? "private" : "shared", threads, bytes, (const char*[]){"same","disjoint","many"}[layout],
               (unsigned long long)operations,
               (unsigned long long)(access_after.read_bytes-access_before.read_bytes),
               (unsigned long long)(access_after.cached_calls-access_before.cached_calls),
               (unsigned long long)(access_after.upper_read_locks-access_before.upper_read_locks),
               (unsigned long long)(access_after.range_read_locks-access_before.range_read_locks),
               (unsigned long long)(access_after.page_locks-access_before.page_locks),
               (unsigned long long)(access_after.private_pages-access_before.private_pages),
               (unsigned long long)(access_after.shared_bytes-access_before.shared_bytes),
               (unsigned long long)(access_after.copy_calls-access_before.copy_calls),
               (unsigned long long)(access_after.snapshot_bytes-access_before.snapshot_bytes),
               (unsigned long long)(access_after.nofault_short-access_before.nofault_short));
    }
}
static unsigned parse(const char *value, unsigned *out, unsigned max) {
    char *copy = strdup(value), *save, *p; unsigned n = 0; assert(copy);
    for (p = strtok_r(copy, ",", &save); p; p = strtok_r(NULL, ",", &save)) { assert(n < max); out[n++] = strtoul(p, NULL, 10); }
    free(copy); assert(n); return n;
}
int main(int argc, char **argv) {
    assert(argc == 11); unsigned data_mib = atoi(argv[2]); files = atoi(argv[3]);
    assert(files > 0 && files <= MAX_FILES && !(data_mib % files)); pages = data_mib * 256 / files;
    unsigned zero_mib = strtoul(argv[9], NULL, 10);
    window_kib = strtoul(argv[10], NULL, 10);
    assert(!window_kib || !(window_kib % 4));
    assert(zero_mib <= data_mib && !(zero_mib % files));
    initial_zero_pages = zero_mib * 256 / files;
    seconds = atof(argv[6]); assert(seconds > 0); view = atoi(argv[8]); cpus = sysconf(_SC_NPROCESSORS_ONLN);
    unsigned threads[MAX_THREADS], sizes[8], nt = parse(argv[4], threads, MAX_THREADS), ns = parse(argv[5], sizes, 8);
    if (view >= 0) { control = open("/dev/idax-control", O_RDWR); assert(control >= 0); }
    for (int f = 0; f < files; f++) { char path[4096]; snprintf(path, sizeof(path), "%s/p08-data-%d", argv[1], f); fds[f] = open(path, O_RDWR); assert(fds[f] >= 0); }
    for (unsigned private = 0; private < 2; private++) {
        if (private) initialize();
        full_verify(); stats(private ? "private_before" : "shared_before");
        char *copy = strdup(argv[7]), *save, *name;
        for (name = strtok_r(copy, ",", &save); name; name = strtok_r(NULL, ",", &save)) {
            unsigned layout = !strcmp(name, "same") ? 0 : !strcmp(name, "disjoint") ? 1 : 2;
            assert(layout != 2 || !strcmp(name, "many"));
            for (unsigned s = 0; s < ns; s++) for (unsigned t = 0; t < nt; t++) bench(threads[t], sizes[s], layout);
        }
        free(copy); full_verify(); stats(private ? "private_after" : "shared_after");
    }
    int oracle = open("/run/p08-expected.bin", O_CREAT|O_TRUNC|O_WRONLY, 0600); assert(oracle >= 0);
    uint32_t buf[1024]; for (unsigned i = 0; i < 1024; i++) buf[i] = 1;
    for (unsigned p = 0; p < pages*(unsigned)files; p += 1024) assert(write(oracle, buf, sizeof(buf)) == sizeof(buf));
    assert(!close(oracle));
    for (int f = 0; f < files; f++) assert(!close(fds[f]));
    if (control >= 0) assert(!close(control));
    return 0;
}
