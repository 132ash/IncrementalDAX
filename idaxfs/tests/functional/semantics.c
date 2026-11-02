/* Exercise the one-page shared-inode writer and its exclusive fallbacks. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <unistd.h>

enum { P = 4096, LANES = 16, WIDTH = P / LANES, TURNS = 2048 };
static int fd;
static pthread_barrier_t gate;
static void barrier(void) {
    int ret = pthread_barrier_wait(&gate);
    assert(!ret || ret == PTHREAD_BARRIER_SERIAL_THREAD);
}
static unsigned char value(unsigned lane, unsigned turn) {
    return (lane * 29 + turn) % 251 + 1;
}
static void *writer(void *arg) {
    unsigned lane = (uintptr_t)arg;
    unsigned char bytes[WIDTH];
    for (unsigned turn = 0; turn < TURNS; turn++) {
        memset(bytes, value(lane, turn), sizeof(bytes));
        barrier();
        assert(pwrite(fd, bytes, sizeof(bytes), lane * WIDTH) == sizeof(bytes));
        barrier();
        barrier();
    }
    return NULL;
}
static void same_page(void) {
    unsigned char bytes[P] = {0};
    assert(pwrite(fd, bytes, P, 0) == P);
    assert(!fsync(fd));
    assert(!pthread_barrier_init(&gate, NULL, LANES + 1));
    pthread_t threads[LANES];
    for (uintptr_t lane = 0; lane < LANES; lane++)
        assert(!pthread_create(&threads[lane], NULL, writer, (void *)lane));
    for (unsigned turn = 0; turn < TURNS; turn++) {
        barrier(); barrier();
        assert(pread(fd, bytes, P, 0) == P);
        for (unsigned lane = 0; lane < LANES; lane++)
            for (unsigned j = 0; j < WIDTH; j++)
                assert(bytes[lane * WIDTH + j] == value(lane, turn));
        if (!(turn % 127)) assert(!fsync(fd));
        barrier();
    }
    for (unsigned lane = 0; lane < LANES; lane++) assert(!pthread_join(threads[lane], NULL));
    assert(!pthread_barrier_destroy(&gate));
}
static void fallback(void) {
    unsigned char expected[4 * P], got[4 * P], bytes[P];
    memset(expected, 0x34, sizeof(expected));
    assert(pwrite(fd, expected, sizeof(expected), 0) == sizeof(expected));
    assert(!fsync(fd));
    unsigned char *user = mmap(NULL, 2 * P, PROT_READ | PROT_WRITE,
                              MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(user != MAP_FAILED);
    memset(user, 0x56, P);
    assert(!mprotect(user + P, P, PROT_NONE));
    struct iovec vec[] = {{user, 128}, {user + P, 128}};
    assert(pwritev(fd, vec, 2, 32) == 128);
    memset(expected + 32, 0x56, 128);
    errno = 0;
    assert(pwrite(fd, user + P, 128, 32) == -1 && errno == EFAULT);
    assert(!mprotect(user + P, P, PROT_READ | PROT_WRITE));
    assert(!madvise(user, 2 * P, MADV_DONTNEED));
    assert(pwrite(fd, user, 512, 512) == 512);
    memset(expected + 512, 0, 512);
    assert(!munmap(user, 2 * P));
    assert(!fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, P, P));
    memset(expected + P, 0, P);
    memset(bytes, 0x78, P);
    assert(pwrite(fd, bytes, 333, P + 17) == 333);
    memset(expected + P + 17, 0x78, 333);
    assert(!fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, 2 * P, P));
    assert(!fallocate(fd, FALLOC_FL_KEEP_SIZE, 2 * P, P));
    memset(expected + 2 * P, 0, P);
    assert(pwrite(fd, bytes, 333, 2 * P + 29) == 333);
    memset(expected + 2 * P + 29, 0x78, 333);
    assert(pread(fd, got, sizeof(got), 0) == sizeof(got));
    assert(!memcmp(got, expected, sizeof(got)));
    /* Concurrent mmap insertion must exclude hot copies. Keep testing both
     * sides of the VMA insertion/removal boundary on the same cached inode. */
    for (unsigned i = 0; i < 512; i++) {
        unsigned char *map = mmap(NULL, P, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        assert(map != MAP_FAILED);
        map[17] = i;
        assert(pread(fd, got, P, 0) == P && got[17] == (unsigned char)i);
        assert(pwrite(fd, bytes, 128, 128) == 128);
        assert(!memcmp(map + 128, bytes, 128));
        assert(!munmap(map, P));
        assert(pwrite(fd, bytes, 128, 256) == 128);
    }
    assert(!fsync(fd));
}
static void security_and_sync(void) {
    int secure = open("secure", O_CREAT | O_RDWR | O_EXCL, 0600);
    assert(secure >= 0);
    unsigned char bytes[P]; memset(bytes, 0xa7, P);
    assert(write(secure, bytes, P) == P);
    assert(!fsync(secure));
    assert(!fchown(secure, 1000, 1000) && !fchmod(secure, 06770));
    pid_t child = fork(); assert(child >= 0);
    if (!child) {
        assert(!setgid(1000) && !setuid(1000));
        assert(pwrite(secure, bytes, 31, 17) == 31);
        struct stat st; assert(!fstat(secure, &st));
        assert(!(st.st_mode & (S_ISUID | S_ISGID)));
        _exit(0);
    }
    int status; assert(waitpid(child, &status, 0) == child && WIFEXITED(status) && !WEXITSTATUS(status));
    assert(!close(secure) && !unlink("secure"));
    int syncfd = open("data", O_RDWR | O_DSYNC); assert(syncfd >= 0);
    for (unsigned i = 0; i < 64; i++) {
        bytes[0] = i;
        assert(pwrite(syncfd, bytes, P, 0) == P);
        unsigned char got[P]; assert(pread(fd, got, P, 0) == P);
        assert(!memcmp(got, bytes, P));
    }
    assert(!close(syncfd));
}
int main(int argc, char **argv) {
    assert(argc == 2);
    char root[4096]; assert(snprintf(root, sizeof(root), "%s/p08-semantics", argv[1]) > 0);
    assert(!mkdir(root, 0700) && !chdir(root));
    fd = open("data", O_CREAT | O_EXCL | O_RDWR, 0600); assert(fd >= 0);
    same_page(); fallback(); security_and_sync();
    assert(!close(fd) && !unlink("data") && !chdir("..") && !rmdir("p08-semantics"));
    puts("P08_SEMANTICS {\"result\":\"PASS\",\"writers\":16,\"same_page_rounds\":2048,\"short_iovec\":true,\"efault\":true,\"demand_fault\":true,\"holes_unwritten\":true,\"vma_cycles\":512,\"setid_clear\":true,\"dsync_writes\":64}");
    return 0;
}
