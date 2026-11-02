/* Keep the displaced PFN alive through a vmsplice pipe reference. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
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
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

static void *pin_mmap(void *, size_t, int, int, int, off_t);
static int pin_fallocate(int, int, off_t, off_t);
static int pin_munmap(void *, size_t);
#define mmap pin_mmap
#define fallocate pin_fallocate
#define munmap pin_munmap
#define main replacement_plain_main
#include "reclaim_replacement.c"
#undef main
#undef munmap
#undef fallocate
#undef mmap

static void *pinned_map;
static int pipe_fds[2];
static uint64_t released_before, scanned_before, batches_before;

static void *pin_mmap(void *address, size_t length, int prot, int flags, int fd, off_t offset) {
    void *map = mmap(address, length, prot, flags, fd, offset);
    if (map != MAP_FAILED) pinned_map = map;
    return map;
}
static int pin_fallocate(int fd, int mode, off_t offset, off_t length) {
    assert(pinned_map && (mode & FALLOC_FL_PUNCH_HOLE) && !offset && length == PAGE);
    assert(!pipe(pipe_fds));
    struct iovec iov = {.iov_base = pinned_map, .iov_len = PAGE};
    ssize_t bytes = vmsplice(pipe_fds[1], &iov, 1, 0);
    int error = bytes < 0 ? errno : 0;
    printf("{\"test\":\"replacement_vmsplice\",\"bytes\":%zd,\"errno\":%d,\"supported\":%s}\n",
           bytes, error, bytes == PAGE ? "true" : "false"); fflush(stdout);
    if (bytes != PAGE) exit(77);
    struct idax_reclaim_stats r = reclaim_stats();
    released_before = r.lazy_released; scanned_before = r.lazy_scanned; batches_before = r.lazy_batches;
    return fallocate(fd, mode, offset, length);
}
static int pin_munmap(void *address, size_t length) {
    assert(address == pinned_map && length == SPAN && !munmap(address, length));
    double start = now();
    struct idax_cache_stats s;
    struct idax_reclaim_stats r;
    do {
        s = stats(); r = reclaim_stats();
        if (s.mmap_retained_pages == 1 && r.lazy_released == released_before + 1 &&
            r.lazy_batches >= batches_before + 3 && now() - start >= 0.35) break;
        usleep(20000);
    } while (now() - start < 5);
    printf("{\"test\":\"replacement_pipe_held\",\"seconds\":%.6f,\"retained_pages\":%llu,\"released_delta\":%llu,\"scanned_delta\":%llu,\"batches_delta\":%llu}\n",
           now() - start, (unsigned long long)s.mmap_retained_pages,
           (unsigned long long)(r.lazy_released - released_before),
           (unsigned long long)(r.lazy_scanned - scanned_before),
           (unsigned long long)(r.lazy_batches - batches_before)); fflush(stdout);
    assert(s.mmap_retained_pages == 1 && r.lazy_released == released_before + 1 && r.lazy_batches >= batches_before + 3);
    uint64_t buffer[PAGE / 8];
    assert(read(pipe_fds[0], buffer, PAGE) == PAGE);
    for (unsigned w = 1; w < PAGE / 8; w++) assert(buffer[w] == buffer[0]);
    assert(!close(pipe_fds[0]) && !close(pipe_fds[1]));
    printf("{\"test\":\"replacement_pipe_drained\",\"bytes\":%u,\"page_token\":%" PRIu64 "}\n", PAGE, buffer[0]); fflush(stdout);
    return 0;
}
int main(int argc, char **argv) { return replacement_plain_main(argc, argv); }
