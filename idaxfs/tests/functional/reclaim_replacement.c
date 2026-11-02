/* Reallocate a mapped file offset while another file owns its old block. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/fiemap.h>
#include <linux/fs.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include "uapi.h"

enum { PAGE = 4096, SPAN = 64 << 20, CHUNK = 1 << 20, MAX_B = 256 << 20 };
static int control, view;
static double now(void) {
    struct timespec t;
    assert(!clock_gettime(CLOCK_MONOTONIC, &t));
    return t.tv_sec + t.tv_nsec * 1e-9;
}
static struct idax_cache_stats stats(void) {
    struct idax_cache_stats s = {.id = view};
    assert(!ioctl(control, IDAX_CACHE_STATS, &s));
    assert(s.resident_pages <= s.resident_limit);
    return s;
}
static struct idax_reclaim_stats reclaim_stats(void) {
    struct idax_reclaim_stats s = {.id = view};
    assert(!ioctl(control, IDAX_RECLAIM_STATS, &s));
    return s;
}
static uint64_t token(unsigned file, unsigned page) {
    return UINT64_C(0xC900000000000000) | ((uint64_t)file << 48) | page;
}
static void fill(uint64_t *buffer, unsigned file, unsigned first, unsigned count) {
    for (unsigned p = 0; p < count; p++)
        for (unsigned w = 0; w < PAGE / 8; w++)
            buffer[p * PAGE / 8 + w] = token(file, first + p);
}
static uint64_t physical(int fd, uint64_t logical) {
    struct fiemap *f = calloc(1, sizeof(*f) + sizeof(struct fiemap_extent));
    assert(f);
    f->fm_start = logical; f->fm_length = PAGE;
    f->fm_flags = FIEMAP_FLAG_SYNC; f->fm_extent_count = 1;
    assert(!ioctl(fd, FS_IOC_FIEMAP, f) && f->fm_mapped_extents == 1);
    struct fiemap_extent e = f->fm_extents[0];
    assert(!(e.fe_flags & (FIEMAP_EXTENT_UNKNOWN | FIEMAP_EXTENT_DELALLOC | FIEMAP_EXTENT_UNWRITTEN)));
    assert(e.fe_logical <= logical && logical < e.fe_logical + e.fe_length);
    free(f);
    return e.fe_physical + logical - e.fe_logical;
}
static int owns(int fd, uint64_t physical_page, uint64_t *logical) {
    struct fiemap *f = calloc(1, sizeof(*f) + 64 * sizeof(struct fiemap_extent));
    assert(f);
    uint64_t start = 0;
    int found = 0;
    do {
        f->fm_start = start; f->fm_length = FIEMAP_MAX_OFFSET - start;
        f->fm_flags = FIEMAP_FLAG_SYNC; f->fm_extent_count = 64;
        assert(!ioctl(fd, FS_IOC_FIEMAP, f));
        if (!f->fm_mapped_extents) break;
        for (unsigned i = 0; i < f->fm_mapped_extents; i++) {
            struct fiemap_extent *e = &f->fm_extents[i];
            assert(!(e->fe_flags & (FIEMAP_EXTENT_UNKNOWN | FIEMAP_EXTENT_DELALLOC | FIEMAP_EXTENT_UNWRITTEN)));
            if (e->fe_physical <= physical_page && physical_page < e->fe_physical + e->fe_length) {
                *logical = e->fe_logical + physical_page - e->fe_physical;
                found = 1;
                break;
            }
        }
        struct fiemap_extent *last = &f->fm_extents[f->fm_mapped_extents - 1];
        if (found || (last->fe_flags & FIEMAP_EXTENT_LAST)) break;
        start = last->fe_logical + last->fe_length;
    } while (1);
    free(f);
    return found;
}
static void verify(int fd, uint64_t *buffer, unsigned file, unsigned bytes) {
    for (unsigned first = 0; first < bytes / PAGE; first += CHUNK / PAGE) {
        unsigned count = (bytes / PAGE - first < CHUNK / PAGE) ? bytes / PAGE - first : CHUNK / PAGE;
        assert(pread(fd, buffer, count * PAGE, (off_t)first * PAGE) == (ssize_t)(count * PAGE));
        for (unsigned p = 0; p < count; p++) {
            uint64_t expected = file == 2 && first + p ? 0 : token(file, first + p);
            for (unsigned w = 0; w < PAGE / 8; w++) assert(buffer[p * PAGE / 8 + w] == expected);
        }
    }
}
int main(int argc, char **argv) {
    assert(argc == 3);
    view = atoi(argv[2]);
    control = open("/dev/idax-control", O_RDWR); assert(control >= 0);
    int dir = open(argv[1], O_RDONLY | O_DIRECTORY); assert(dir >= 0);
    int a = openat(dir, "p09-replacement-A", O_CREAT | O_EXCL | O_RDWR, 0600);
    int b = openat(dir, "p09-replacement-B", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(a >= 0 && b >= 0 && !ftruncate(a, SPAN));
    uint64_t *buffer = malloc(CHUNK); assert(buffer);
    struct idax_cache_stats initial = stats();
    uint64_t released = reclaim_stats().lazy_released;
    assert(!initial.mmap_retained_pages && initial.resident_pages * 100 < initial.resident_limit * 70);
    fill(buffer, 1, 0, 1);
    assert(pwrite(a, buffer, PAGE, 0) == PAGE && !fsync(a));
    uint64_t old_physical = physical(a, 0);
    volatile uint64_t *map = mmap(NULL, SPAN, PROT_READ | PROT_WRITE, MAP_SHARED, a, 0);
    assert(map != MAP_FAILED);
    for (unsigned w = 0; w < PAGE / 8; w++) assert(map[w] == token(1, 0));
    assert(stats().mmap_retained_pages == 1);
    assert(!fallocate(a, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, 0, PAGE) && !fsync(a));
    unsigned b_bytes = 0;
    uint64_t reused_offset = 0;
    int reused = 0;
    while (b_bytes < MAX_B) {
        fill(buffer, 3, b_bytes / PAGE, CHUNK / PAGE);
        assert(pwrite(b, buffer, CHUNK, b_bytes) == CHUNK && !fsync(b));
        b_bytes += CHUNK;
        if (owns(b, old_physical, &reused_offset)) { reused = 1; break; }
    }
    printf("{\"test\":\"replacement_allocation\",\"old_physical\":%" PRIu64 ",\"b_bytes\":%u,\"b_reused_offset\":%" PRIu64 ",\"reused\":%s}\n",
           old_physical, b_bytes, reused_offset, reused ? "true" : "false"); fflush(stdout);
    assert(reused && stats().resident_pages * 100 < initial.resident_limit * 85);
    fill(buffer, 2, 0, 1);
    assert(pwrite(a, buffer, PAGE, 0) == PAGE && !fsync(a));
    uint64_t new_physical = physical(a, 0);
    assert(new_physical != old_physical);
    for (unsigned w = 0; w < PAGE / 8; w++) assert(map[w] == token(2, 0));
    struct idax_cache_stats replaced = stats();
    printf("{\"test\":\"replacement_fault\",\"old_physical\":%" PRIu64 ",\"new_physical\":%" PRIu64 ",\"retained_pages\":%llu,\"resident_pages\":%llu}\n",
           old_physical, new_physical, (unsigned long long)replaced.mmap_retained_pages,
           (unsigned long long)replaced.resident_pages); fflush(stdout);
    assert(replaced.mmap_retained_pages == 2);
    assert(!munmap((void *)map, SPAN));
    double start = now();
    struct idax_cache_stats final;
    struct idax_reclaim_stats r;
    do {
        final = stats(); r = reclaim_stats();
        if (!final.mmap_retained_pages && r.lazy_released >= released + 2) break;
        usleep(20000);
    } while (now() - start < 5);
    verify(a, buffer, 2, SPAN);
    verify(b, buffer, 3, b_bytes);
    int verified = !final.mmap_retained_pages && r.lazy_released >= released + 2;
    printf("{\"test\":\"reclaim_replacement\",\"seconds\":%.6f,\"retained_pages\":%llu,\"released_delta\":%llu,\"lazy_scanned\":%llu,\"lazy_batches\":%llu,\"candidate_pages\":%llu,\"a_verified_bytes\":%u,\"b_verified_bytes\":%u,\"data_verified\":true,\"verified\":%s}\n",
           now() - start, (unsigned long long)final.mmap_retained_pages,
           (unsigned long long)(r.lazy_released - released), (unsigned long long)r.lazy_scanned,
           (unsigned long long)r.lazy_batches, (unsigned long long)r.lazy_candidate_pages,
           SPAN, b_bytes, verified ? "true" : "false"); fflush(stdout);
    assert(!close(a) && !close(b));
    assert(!unlinkat(dir, "p09-replacement-A", 0) && !unlinkat(dir, "p09-replacement-B", 0) && !fsync(dir));
    free(buffer); assert(!close(dir) && !close(control));
    return verified ? 0 : 2;
}
