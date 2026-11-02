/* Fault-injected registration failures must leave resident pages reclaimable. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/uio.h>
#include <unistd.h>
#include "uapi.h"

enum { PAGE = 4096 };
static unsigned pages = 256;
static int control, view;
static const char *parameter = "/sys/module/handoff/parameters/track_fail_after";
static void inject(int n) {
    int fd = open(parameter, O_WRONLY); assert(fd >= 0);
    char value[32]; int len = snprintf(value, sizeof(value), "%d\n", n);
    assert(write(fd, value, len) == len); assert(!close(fd));
}
static struct idax_cache_stats stats(void) {
    struct idax_cache_stats s = {.id=view};
    assert(!ioctl(control, IDAX_CACHE_STATS, &s));
    assert(s.resident_pages <= s.resident_limit); return s;
}
static ssize_t remote(void *map, int write_to_mapping) {
    unsigned char value = 0x53;
    struct iovec local = {.iov_base=&value, .iov_len=1};
    struct iovec target = {.iov_base=map, .iov_len=1};
    return write_to_mapping ? process_vm_writev(getpid(), &local, 1, &target, 1, 0) :
                             process_vm_readv(getpid(), &local, 1, &target, 1, 0);
}
int main(int argc, char **argv) {
    assert(argc == 3 || argc == 4); view = atoi(argv[2]);
    if (argc == 4) pages = strtoul(argv[3], NULL, 10);
    assert(pages >= 2 && pages <= 16384);
    control = open("/dev/idax-control", O_RDWR); assert(control >= 0);
    struct idax_cache_stats initial = stats();
    char path[4096]; snprintf(path, sizeof(path), "%s/p09-track-failure", argv[1]);
    int fd = open(path, O_CREAT|O_EXCL|O_RDWR, 0600); assert(fd >= 0);
    unsigned char bytes[PAGE]; memset(bytes, 0x42, sizeof(bytes));
    for (unsigned p = 0; p < pages; p++) assert(pwrite(fd, bytes, PAGE, (off_t)p*PAGE) == PAGE);
    assert(!fsync(fd));
    unsigned char *map = mmap(NULL, pages*PAGE, PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0);
    assert(map != MAP_FAILED);
    unsigned failed = 0;
    for (unsigned p = 0; p < pages; p++) {
        inject(0); errno = 0;
        assert(remote(map + p*PAGE, p & 1) == -1);
        assert(errno == ENOMEM || errno == EFAULT); failed++;
        inject(-1);
    }
    assert(!munmap(map, pages*PAGE));
    usleep(300000);
    struct idax_cache_stats after = stats();
    printf("{\"test\":\"track_failure\",\"failed_faults\":%u,\"retained_before\":%llu,\"retained_after\":%llu}\n",
           failed, (unsigned long long)initial.mmap_retained_pages,
           (unsigned long long)after.mmap_retained_pages); fflush(stdout);
    if (after.mmap_retained_pages != initial.mmap_retained_pages) return 2;

    /* An existing registration is reused even with the allocator set to fail. */
    map = mmap(NULL, pages*PAGE, PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0); assert(map != MAP_FAILED);
    assert(remote(map, 0) == 1);
    unsigned char *alias = mmap(NULL, PAGE, PROT_READ, MAP_SHARED, fd, 0); assert(alias != MAP_FAILED);
    inject(0); assert(remote(alias, 0) == 1);
    assert(remote(map + PAGE, 0) == -1); inject(-1);
    assert(stats().mmap_retained_pages == initial.mmap_retained_pages + 1);
    map[0] = 0x61; assert(alias[0] == 0x61 && !fsync(fd));
    assert(!munmap(alias, PAGE) && !munmap(map, pages*PAGE));
    for (unsigned i = 0; i < 200 && stats().mmap_retained_pages != initial.mmap_retained_pages; i++) usleep(20000);
    assert(stats().mmap_retained_pages == initial.mmap_retained_pages);

    /* The failed faults left file contents unchanged; a successful alias changed byte zero. */
    for (unsigned p = 0; p < pages; p++) {
        assert(pread(fd, bytes, PAGE, (off_t)p*PAGE) == PAGE);
        for (unsigned i = 0; i < PAGE; i++) assert(bytes[i] == (!p && !i ? 0x61 : 0x42));
    }
    assert(!close(fd) && !unlink(path) && !close(control));
    puts("{\"test\":\"track_failure_recovery\",\"existing_alias_preserved\":true,\"verified\":true}");
    return 0;
}
