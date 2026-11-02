/* File-token oracle shared with the timed reads and independent snapshot check. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include "uapi.h"

enum { PAGE = 4096, WINDOW = 512 };
static int fd, control, view;
static unsigned pages;
static uint32_t *versions;
static atomic_int running, started;
static double now(void) { struct timespec t; assert(!clock_gettime(CLOCK_MONOTONIC, &t)); return t.tv_sec + t.tv_nsec*1e-9; }
static uint64_t token(unsigned page, unsigned version) { return (UINT64_C(0xA5)<<56) | ((uint64_t)page<<24) | version; }
static struct idax_cache_stats stats(void) {
    struct idax_cache_stats s = {.id=view}; assert(!ioctl(control, IDAX_CACHE_STATS, &s));
    assert(s.resident_pages <= s.resident_limit && s.peak_resident_pages <= s.resident_limit);
    return s;
}
static struct idax_reclaim_stats reclaim_stats(void) {
    struct idax_reclaim_stats s = {.id=view}; assert(!ioctl(control, IDAX_RECLAIM_STATS, &s)); return s;
}
static void fill(uint64_t *map, unsigned first, unsigned count, unsigned version) {
    for (unsigned p = 0; p < count; p++) {
        for (unsigned w = 0; w < PAGE/8; w++) map[p*PAGE/8+w] = token(first+p, version);
        versions[first+p] = version;
    }
}
static void check(const uint64_t *map, unsigned first, unsigned count) {
    for (unsigned p = 0; p < count; p++) for (unsigned w = 0; w < PAGE/8; w++)
        assert(map[p*PAGE/8+w] == token(first+p, versions[first+p]));
}
static uint64_t *mapping(unsigned first, unsigned count) {
    uint64_t *p = mmap(NULL, (size_t)count*PAGE, PROT_READ|PROT_WRITE, MAP_SHARED, fd, (off_t)first*PAGE);
    assert(p != MAP_FAILED); return p;
}
static void drain(unsigned retained, uint64_t released, const char *stage) {
    double start = now(); struct idax_cache_stats s; struct idax_reclaim_stats r;
    do {
        s = stats(); r = reclaim_stats();
        if (s.mmap_retained_pages <= retained && r.lazy_released >= released) break;
        usleep(20000);
    } while (now() - start < 15);
    printf("{\"test\":\"reclaim_drain\",\"stage\":\"%s\",\"seconds\":%.6f,\"retained_pages\":%llu,\"resident_pages\":%llu,\"evictions\":%llu,\"reloads\":%llu,\"lazy_candidates\":%llu,\"lazy_candidate_pages\":%llu,\"lazy_scanned\":%llu,\"lazy_released\":%llu,\"lazy_batches\":%llu,\"lazy_overflows\":%llu,\"lazy_oldest_ms\":%llu}\n",
           stage, now()-start, (unsigned long long)s.mmap_retained_pages,
           (unsigned long long)s.resident_pages, (unsigned long long)s.evictions,
           (unsigned long long)s.reloads, (unsigned long long)r.lazy_candidates,
           (unsigned long long)r.lazy_candidate_pages, (unsigned long long)r.lazy_scanned,
           (unsigned long long)r.lazy_released, (unsigned long long)r.lazy_batches,
           (unsigned long long)r.lazy_overflows, (unsigned long long)r.lazy_oldest_ms); fflush(stdout);
    assert(s.mmap_retained_pages <= retained && r.lazy_released >= released);
}
static void sliding(void) {
    struct idax_cache_stats before = stats(); double start = now();
    assert(pages > before.resident_limit * 2);
    for (unsigned first = 0; first < pages; first += WINDOW) {
        uint64_t released = reclaim_stats().lazy_released;
        uint64_t *p = mapping(first, WINDOW); check(p, first, WINDOW);
        fill(p, first, WINDOW, 2); assert(!munmap(p, WINDOW*PAGE));
        drain(0, released+WINDOW, "sliding");
    }
    assert(!fsync(fd)); struct idax_cache_stats after = stats();
    assert(after.evictions > before.evictions && after.reloads > before.reloads);
    printf("{\"test\":\"reclaim_sliding\",\"bytes\":%llu,\"resident_limit\":%llu,\"windows\":%u,\"seconds\":%.6f,\"verified\":true}\n",
           (unsigned long long)pages*PAGE, (unsigned long long)after.resident_limit, pages/WINDOW, now()-start);
}
static void aliases(void) {
    uint64_t released = reclaim_stats().lazy_released;
    int ready[2], release[2]; assert(!pipe(ready) && !pipe(release));
    uint64_t *a = mapping(0, WINDOW), *b = mapping(0, WINDOW); check(a, 0, WINDOW); check(b, 0, WINDOW);
    pid_t child = fork(); assert(child >= 0);
    if (!child) {
        assert(!close(ready[0]) && !close(release[1])); char message='r';
        /* Fork may defer copying file PTEs; establish both child aliases. */
        check(a, 0, WINDOW); check(b, 0, WINDOW);
        assert(write(ready[1], &message, 1) == 1 && read(release[0], &message, 1) == 1);
        check(a, 0, WINDOW); check(b, 0, WINDOW);
        fill(b+(WINDOW-1)*PAGE/8, WINDOW-1, 1, 3); assert(!fsync(fd));
        _exit(0); /* Exit must release both inherited aliases. */
    }
    assert(!close(ready[1]) && !close(release[0])); char message;
    assert(read(ready[0], &message, 1) == 1);
    assert(!munmap(b, WINDOW*PAGE)); assert(!munmap(a, WINDOW/2*PAGE));
    usleep(300000);
    struct idax_cache_stats active=stats();
    printf("{\"test\":\"reclaim_active_child\",\"retained_pages\":%llu,\"resident_pages\":%llu}\n",
           (unsigned long long)active.mmap_retained_pages,(unsigned long long)active.resident_pages); fflush(stdout);
    assert(active.mmap_retained_pages >= WINDOW); /* Child owns the full range. */
    assert(write(release[1], "x", 1) == 1); int status;
    assert(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    versions[WINDOW-1] = 3;
    uint64_t *remaining = a + (WINDOW/2)*PAGE/8;
    check(remaining, WINDOW/2, WINDOW/2);
    void *target = mmap(NULL, WINDOW/2*PAGE, PROT_NONE, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0); assert(target != MAP_FAILED);
    uint64_t *moved = mremap(remaining, WINDOW/2*PAGE, WINDOW/2*PAGE, MREMAP_MAYMOVE|MREMAP_FIXED, target);
    assert(moved == target); check(moved, WINDOW/2, WINDOW/2);
    usleep(300000); check(moved, WINDOW/2, WINDOW/2);
    assert(stats().mmap_retained_pages >= WINDOW/2);
    assert(!munmap(moved, WINDOW/2*PAGE));
    assert(!close(ready[0]) && !close(release[1])); drain(0, released+WINDOW, "fork_partial_mremap");
    released = reclaim_stats().lazy_released;
    for (unsigned i = 0; i < 16; i++) { uint64_t *p = mapping(0, WINDOW); check(p, 0, WINDOW); assert(!munmap(p, WINDOW*PAGE)); }
    drain(0, released+WINDOW, "reuse");
    puts("{\"test\":\"reclaim_aliases\",\"fork_exit\":true,\"partial_munmap\":true,\"mremap\":true,\"remaps\":16,\"verified\":true}");
}
static void deferred_fork(void) {
    uint64_t released=reclaim_stats().lazy_released;
    uint64_t *p=mapping(WINDOW,WINDOW); check(p,WINDOW,WINDOW);
    int ready[2], resume[2]; assert(!pipe(ready) && !pipe(resume));
    pid_t child=fork(); assert(child>=0);
    if(!child) {
        assert(!close(ready[0]) && !close(resume[1])); char c='r';
        assert(write(ready[1],&c,1)==1 && read(resume[0],&c,1)==1);
        check(p,WINDOW,WINDOW); _exit(0);
    }
    assert(!close(ready[1]) && !close(resume[0])); char c;
    assert(read(ready[0],&c,1)==1 && !munmap(p,WINDOW*PAGE));
    drain(0,released+WINDOW,"fork_before_child_fault");
    released=reclaim_stats().lazy_released;
    assert(write(resume[1],"x",1)==1); int status;
    assert(waitpid(child,&status,0)==child && WIFEXITED(status) && !WEXITSTATUS(status));
    assert(!close(ready[0]) && !close(resume[1]));
    drain(0,released+WINDOW,"fork_after_child_exit");
    puts("{\"test\":\"reclaim_deferred_fork\",\"child_faults_after_release\":true,\"verified\":true}");
}
static void *writer(void *unused) {
    (void)unused; uint64_t buf[PAGE/8]; atomic_store(&started, 1);
    for (unsigned pass = 0; pass < 4; pass++) for (unsigned p = pages/2; p < pages; p++) {
        for (unsigned w = 0; w < PAGE/8; w++) buf[w] = token(p, 5);
        assert(pwrite(fd, buf, PAGE, (off_t)p*PAGE) == PAGE);
        if (!(p % 512)) assert(!fsync(fd));
    }
    atomic_store(&running, 0); return NULL;
}
static void concurrent(void) {
    uint64_t released = reclaim_stats().lazy_released;
    pthread_t id; atomic_store(&running, 1); assert(!pthread_create(&id, NULL, writer, NULL));
    while (!atomic_load(&started)) sched_yield();
    unsigned loops = 0;
    do {
        unsigned first = (loops * WINDOW) % (pages/2);
        uint64_t *p = mapping(first, WINDOW); check(p, first, WINDOW);
        uint64_t buf[PAGE/8]; assert(pread(fd, buf, PAGE, (off_t)first*PAGE) == PAGE); check(buf, first, 1);
        assert(!munmap(p, WINDOW*PAGE)); loops++;
    } while (atomic_load(&running));
    assert(loops && !pthread_join(id, NULL));
    for (unsigned p = pages/2; p < pages; p++) versions[p] = 5;
    drain(0, released+WINDOW, "concurrent");
    printf("{\"test\":\"reclaim_concurrent\",\"mapped_windows\":%u,\"written_bytes\":%llu,\"verified\":true}\n",
           loops, (unsigned long long)pages/2*PAGE*4);
}
static void truncate_case(const char *root) {
    char path[4096]; snprintf(path, sizeof(path), "%s/p09-truncate", root);
    int truncfd = open(path, O_CREAT|O_EXCL|O_RDWR, 0600); assert(truncfd >= 0 && !ftruncate(truncfd, WINDOW*PAGE));
    unsigned char *p = mmap(NULL, WINDOW*PAGE, PROT_READ|PROT_WRITE, MAP_SHARED, truncfd, 0); assert(p != MAP_FAILED);
    memset(p, 0xa7, WINDOW*PAGE); assert(!munmap(p+WINDOW/2*PAGE, WINDOW/2*PAGE));
    assert(!ftruncate(truncfd, WINDOW/2*PAGE) && !ftruncate(truncfd, WINDOW*PAGE));
    for (unsigned i = 0; i < WINDOW/2*PAGE; i++) assert(p[i] == 0xa7);
    assert(!munmap(p, WINDOW/2*PAGE));
    unsigned char buf[PAGE];
    for (unsigned page = WINDOW/2; page < WINDOW; page++) { assert(pread(truncfd, buf, PAGE, page*PAGE) == PAGE); for (unsigned i = 0; i < PAGE; i++) assert(!buf[i]); }
    assert(!fsync(truncfd) && !close(truncfd) && !unlink(path)); drain(0, 0, "truncate");
    puts("{\"test\":\"reclaim_truncate\",\"verified\":true}");
}
static void low_pressure(void) {
    struct idax_cache_stats before=stats(); struct idax_reclaim_stats initial=reclaim_stats();
    assert(before.resident_pages*100 < before.resident_limit*85);
    uint64_t *p=mapping(0,pages); check(p,0,pages); fill(p,0,pages,7);
    assert(stats().resident_pages*100 < before.resident_limit*85);
    double start=now(); assert(!munmap(p,(size_t)pages*PAGE));
    usleep(50000); assert(reclaim_stats().lazy_released==initial.lazy_released);
    drain(0,initial.lazy_released+pages,"low_pressure");
    struct idax_cache_stats after=stats();
    assert(before.resident_pages >= after.resident_pages+pages);
    printf("{\"test\":\"reclaim_low_pressure\",\"mapped_bytes\":%llu,\"seconds\":%.6f,\"resident_before\":%llu,\"resident_after\":%llu,\"verified\":true}\n",
           (unsigned long long)pages*PAGE,now()-start,(unsigned long long)before.resident_pages,(unsigned long long)after.resident_pages);
}
int main(int argc, char **argv) {
    assert(argc == 5); view = atoi(argv[2]); pages = atoi(argv[3])*256; assert(pages && !(pages % WINDOW));
    control = open("/dev/idax-control", O_RDWR); assert(control >= 0);
    char path[4096]; snprintf(path, sizeof(path), "%s/p08-data-0", argv[1]); fd = open(path, O_RDWR); assert(fd >= 0);
    int oracle = open("/run/p08-expected.bin", O_RDWR); assert(oracle >= 0);
    versions = calloc(pages, sizeof(*versions)); assert(versions);
    assert(pread(oracle, versions, pages*sizeof(*versions), 0) == (ssize_t)(pages*sizeof(*versions)));
    if (!strcmp(argv[4],"low-pressure")) low_pressure();
    else { assert(!strcmp(argv[4],"pressure")); sliding(); aliases(); deferred_fork(); concurrent(); truncate_case(argv[1]); }
    assert(reclaim_stats().lazy_released>0); assert(!fsync(fd));
    uint64_t buf[16*PAGE/8];
    for (unsigned first = 0; first < pages; first += 16) { assert(pread(fd, buf, sizeof(buf), (off_t)first*PAGE) == sizeof(buf)); check(buf, first, 16); }
    assert(pwrite(oracle, versions, pages*sizeof(*versions), 0) == (ssize_t)(pages*sizeof(*versions)));
    assert(!close(oracle) && !close(fd) && !close(control)); free(versions);
    printf("{\"test\":\"reclaim_complete\",\"verified_bytes\":%llu,\"verified\":true}\n", (unsigned long long)pages*PAGE);
    return 0;
}
