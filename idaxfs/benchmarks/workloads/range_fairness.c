/* Round 08's file oracle, with overlapping 1 MiB reads and 4 KiB writes. */
#include "write_common.h"

enum { FAIR_READ_BYTES = 1 << 20, FAIR_BUCKETS = 64 * 256 };
static atomic_uint fair_ready;
static atomic_bool fair_go, fair_stop;
static uint64_t fair_histogram[FAIR_BUCKETS], fair_max_ns;
static unsigned fair_final_version;
static double fair_seconds;

struct fair_worker {
    unsigned cpu;
    int writing;
    uint64_t operations;
};

static uint64_t fair_now_ns(void) {
    struct timespec t;
    assert(!clock_gettime(CLOCK_MONOTONIC, &t));
    return (uint64_t)t.tv_sec * UINT64_C(1000000000) + t.tv_nsec;
}

/* Every write contributes. Each exponent has 256 buckets: <=0.391% relative
 * width for >=256 ns, and 1 ns width below it. Quantiles use upper bounds. */
static void fair_latency(uint64_t ns) {
    unsigned exponent = ns ? 63 - __builtin_clzll(ns) : 0;
    unsigned shift = exponent > 8 ? exponent - 8 : 0;
    unsigned fraction = ns ? (ns - (UINT64_C(1) << exponent)) >> shift : 0;
    fair_histogram[exponent * 256 + fraction]++;
    if (ns > fair_max_ns) fair_max_ns = ns;
}

static double fair_quantile(uint64_t count, unsigned percentile) {
    uint64_t target = (count * percentile + 99) / 100, seen = 0;
    assert(count);
    for (unsigned i = 0; i < FAIR_BUCKETS; i++) {
        seen += fair_histogram[i];
        if (seen >= target) {
            unsigned exponent = i / 256, fraction = i % 256;
            unsigned shift = exponent > 8 ? exponent - 8 : 0;
            return ((double)(UINT64_C(1) << exponent) +
                    (double)(fraction + 1) * (UINT64_C(1) << shift)) / 1000;
        }
    }
    abort();
}

static void fair_check(const uint64_t *buffer) {
    uint64_t value = buffer[0];
    unsigned current_version = value & 0xffffff;
    assert(current_version && value == token(0, 0, current_version));
    for (unsigned word = 1; word < PAGE / 8; word++) assert(buffer[word] == value);
    for (unsigned page = 1; page < FAIR_READ_BYTES / PAGE; page++) {
        value = token(0, page, 1);
        assert(buffer[page * PAGE / 8] == value);
        assert(buffer[(page + 1) * PAGE / 8 - 1] == value);
    }
}

static void *fair_worker(void *argument) {
    struct fair_worker *w = argument;
    cpu_set_t set; CPU_ZERO(&set); CPU_SET(w->cpu % cpus, &set);
    assert(!pthread_setaffinity_np(pthread_self(), sizeof(set), &set));
    size_t bytes = w->writing ? PAGE : FAIR_READ_BYTES;
    uint64_t *buffer = malloc(bytes); assert(buffer); memset(buffer, 0, bytes);
    if (w->writing) fill(buffer, 0, 0, 1, 1);
    else {
        uint64_t until = fair_now_ns() + UINT64_C(250000000);
        do {
            assert(pread(fds[0], buffer, bytes, 0) == (ssize_t)bytes);
            fair_check(buffer);
        } while (fair_now_ns() < until);
    }
    atomic_fetch_add_explicit(&fair_ready, 1, memory_order_release);
    while (!atomic_load_explicit(&fair_go, memory_order_acquire)) sched_yield();
    while (!atomic_load_explicit(&fair_stop, memory_order_acquire)) {
        if (w->writing) {
            unsigned next_version = 2 + w->operations % ((1U << 24) - 2);
            fill(buffer, 0, 0, next_version, 1);
            uint64_t start = fair_now_ns();
            assert(pwrite(fds[0], buffer, PAGE, 0) == PAGE);
            fair_latency(fair_now_ns() - start);
            fair_final_version = next_version;
        } else {
            assert(pread(fds[0], buffer, bytes, 0) == (ssize_t)bytes);
            fair_check(buffer);
        }
        w->operations++;
    }
    free(buffer);
    return NULL;
}

static void fair_bench(unsigned readers) {
    unsigned workers = readers + 1;
    assert(readers && workers <= MAX_THREADS && workers <= (unsigned)cpus);
    uint64_t initial[PAGE / 8]; fill(initial, 0, 0, 1, 1);
    assert(pwrite(fds[0], initial, PAGE, 0) == PAGE && !fsync(fds[0]));
    versions[0] = fair_final_version = 1;
    memset(fair_histogram, 0, sizeof(fair_histogram)); fair_max_ns = 0;
    atomic_store(&fair_ready, 0); atomic_store(&fair_go, 0); atomic_store(&fair_stop, 0);
    struct fair_worker ws[MAX_THREADS] = {0}; pthread_t ids[MAX_THREADS];
    for (unsigned i = 0; i < workers; i++) {
        ws[i] = (struct fair_worker){.cpu=i, .writing=i==readers};
        assert(!pthread_create(&ids[i], NULL, fair_worker, &ws[i]));
    }
    while (atomic_load_explicit(&fair_ready, memory_order_acquire) != workers) sched_yield();
    uint64_t start = fair_now_ns(), deadline = start + fair_seconds * 1e9;
    atomic_store_explicit(&fair_go, 1, memory_order_release);
    struct timespec stop = {.tv_sec=deadline/UINT64_C(1000000000), .tv_nsec=deadline%UINT64_C(1000000000)};
    int rc; do { rc = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &stop, NULL); } while (rc == EINTR);
    assert(!rc);
    atomic_store_explicit(&fair_stop, 1, memory_order_release);
    for (unsigned i = 0; i < workers; i++) assert(!pthread_join(ids[i], NULL));
    double elapsed = (fair_now_ns() - start) / 1e9;
    uint64_t reads = 0, writes = ws[readers].operations;
    for (unsigned i = 0; i < readers; i++) { assert(ws[i].operations); reads += ws[i].operations; }
    assert(writes); versions[0] = fair_final_version;
    printf("{\"test\":\"range_fairness\",\"readers\":%u,\"writers\":1,\"read_bytes\":%u,\"write_bytes\":%u,\"seconds\":%.6f,\"read_operations\":%llu,\"write_operations\":%llu,\"read_iops\":%.3f,\"read_mib_s\":%.3f,\"writer_iops\":%.3f,\"writer_p50_us\":%.3f,\"writer_p99_us\":%.3f,\"writer_max_us\":%.3f,\"writer_latency_samples\":%llu,\"latency_quantile\":\"bucket_upper_bound\",\"latency_bucket_relative_width\":0.00390625,\"latency_bucket_min_ns\":1,\"page0_words_verified_per_read\":512,\"other_page_words_verified\":2,\"final_version\":%u,\"verified\":true}\n",
           readers, FAIR_READ_BYTES, PAGE, elapsed, (unsigned long long)reads, (unsigned long long)writes,
           reads/elapsed, reads/elapsed, writes/elapsed, fair_quantile(writes,50), fair_quantile(writes,99),
           fair_max_ns/1000.0, (unsigned long long)writes, fair_final_version);
    fflush(stdout); verify_all("range_fairness", 0);
    for (int f = 0; f < files; f++) assert(!fsync(fds[f]));
    status("range_fairness");
}

int main(int argc, char **argv) {
    assert(argc == 7);
    unsigned mib = atoi(argv[2]); files = atoi(argv[3]); fair_seconds = atof(argv[5]); view = atoi(argv[6]);
    assert(files > 0 && files <= MAX_FILES && !(mib % files) && fair_seconds > 0);
    pages = mib * 256 / files; assert(pages >= FAIR_READ_BYTES / PAGE && !(pages % SEQ_PAGES));
    cpus = sysconf(_SC_NPROCESSORS_ONLN);
    versions = calloc((size_t)files * pages, sizeof(*versions)); assert(versions);
    if (view >= 0) { control = open("/dev/idax-control", O_RDWR); assert(control >= 0); }
    for (int f = 0; f < files; f++) {
        char path[4096]; snprintf(path, sizeof(path), "%s/p08-data-%d", argv[1], f);
        fds[f] = open(path, O_RDWR); assert(fds[f] >= 0);
    }
    initialize(1); verify_all("range_prepared", 0);
    char *save, *part;
    for (part = strtok_r(argv[4], ",", &save); part; part = strtok_r(NULL, ",", &save)) fair_bench(atoi(part));
    FILE *oracle = fopen("/run/p08-expected.bin", "wb"); assert(oracle);
    assert(fwrite(versions, sizeof(*versions), (size_t)files*pages, oracle) == (size_t)files*pages && !fclose(oracle));
    for (int f = 0; f < files; f++) assert(!close(fds[f]));
    if (control >= 0) assert(!close(control));
    free(versions);
    return 0;
}
