/* One first and one resident sequential read of a verified file. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include "io_boundary.h"

static double now(void) {
    struct timespec t;
    assert(!clock_gettime(CLOCK_MONOTONIC, &t));
    return t.tv_sec + t.tv_nsec * 1e-9;
}
static int compare(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}
static long read_sectors(void) {
    FILE *f = fopen("/sys/block/vdb/stat", "r");
    long reads, merged, sectors;
    if (!f) return 0;
    assert(fscanf(f, "%ld %ld %ld", &reads, &merged, &sectors) == 3);
    fclose(f); return sectors;
}
int main(int argc, char **argv) {
    assert(argc == 2);
    int fd = open(argv[1], O_RDONLY);
    assert(fd >= 0);
    struct stat st;
    assert(!fstat(fd, &st) && st.st_size > 0 && !(st.st_size % 65536));
    unsigned char *buffer = malloc(65536);
    assert(buffer);
    memset(buffer, 0, 65536);
    assert(!fsync(fd));
    assert(!posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED));
    unsigned char *mapping = mmap(NULL, st.st_size, PROT_READ, MAP_SHARED, fd, 0);
    assert(mapping != MAP_FAILED);
    unsigned char *resident = malloc(st.st_size / 4096);
    double *latency = malloc(st.st_size / 65536 * sizeof(double));
    assert(resident && latency);
    for (int pass = 0; pass < 2; pass++) {
        assert(!mincore(mapping, st.st_size, resident));
        unsigned long resident_pages = 0;
        for (off_t p = 0; p < st.st_size / 4096; p++) resident_pages += resident[p] & 1;
        io_boundary("begin", pass ? "stream_second" : "stream_first", 1, 65536);
        struct rusage before, after;
        assert(!getrusage(RUSAGE_SELF, &before));
        long sectors = read_sectors();
        double start = now();
        for (off_t offset = 0; offset < st.st_size; offset += 65536) {
            double tick = now();
            assert(pread(fd, buffer, 65536, offset) == 65536);
            latency[offset / 65536] = (now() - tick) * 1e6;
            assert(buffer[0] == 'Q' && buffer[65535] == 'Q');
        }
        double seconds = now() - start;
        long read_bytes = (read_sectors() - sectors) * 512;
        assert(!getrusage(RUSAGE_SELF, &after));
        io_boundary("end", pass ? "stream_second" : "stream_first", 1, 65536);
        size_t samples = st.st_size / 65536;
        qsort(latency, samples, sizeof(double), compare);
        printf("{\"test\":\"stream_read\",\"pass\":%d,\"bytes\":%lld,\"seconds\":%.9f,\"mib_s\":%.6f,\"resident_pages_before\":%lu,\"guest_block_read_bytes\":%ld,\"p50_us\":%.3f,\"p95_us\":%.3f,\"p99_us\":%.3f,\"minor_faults\":%ld,\"major_faults\":%ld}\n",
               pass, (long long)st.st_size, seconds, st.st_size / seconds / 1048576.0,
               resident_pages, read_bytes, latency[samples/2], latency[samples*95/100], latency[samples*99/100],
               after.ru_minflt-before.ru_minflt, after.ru_majflt-before.ru_majflt);
    }
    free(resident); free(latency); assert(!munmap(mapping, st.st_size));
    free(buffer);
    close(fd);
    return 0;
}
