#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/falloc.h>
#include <linux/fs.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <unistd.h>

#define P 4096
#define CHECK(expr) do { if (!(expr)) { \
    fprintf(stderr, "%s:%d: %s: %s\n", __FILE__, __LINE__, #expr, strerror(errno)); \
    exit(1); } } while (0)
static unsigned char expected[4 * P], readback[4 * P];
static unsigned int checks;
static void verify(int fd, size_t size)
{
    CHECK(pread(fd, readback, size, 0) == (ssize_t)size);
    CHECK(!memcmp(readback, expected, size));
    checks++;
}
static void warm(int fd)
{
    for (unsigned int i = 0; i != 4; ++i)
        verify(fd, 3 * P);
}
int main(int argc, char **argv)
{
    char path[4096];
    CHECK(argc == 2);
    CHECK(snprintf(path, sizeof(path), "%s/p11-semantics-XXXXXX", argv[1]) < (int)sizeof(path));
    int fd = mkstemp(path);
    CHECK(fd >= 0);
    for (unsigned int i = 0; i != sizeof(expected); ++i)
        expected[i] = (unsigned char)((i * 29 + (i >> 12) * 71) % 251);
    CHECK(pwrite(fd, expected, 3 * P, 0) == 3 * P);
    CHECK(fsync(fd) == 0);
    warm(fd);

    /* Exact-page, unaligned, cross-page, vectored, and EOF boundaries. */
    CHECK(pread(fd, readback, P - 31, 17) == P - 31);
    CHECK(!memcmp(readback, expected + 17, P - 31));
    CHECK(pread(fd, readback, P, P - 13) == P);
    CHECK(!memcmp(readback, expected + P - 13, P));
    CHECK(pread(fd, readback, P, 3 * P - 19) == 19);
    CHECK(!memcmp(readback, expected + 3 * P - 19, 19));
    CHECK(pread(fd, readback, P, 3 * P) == 0);
    struct iovec v[3] = {{readback, 37}, {readback + 101, 59}, {readback + 512, P - 96}};
    CHECK(preadv(fd, v, 3, P) == P);
    CHECK(!memcmp(readback, expected + P, 37));
    CHECK(!memcmp(readback + 101, expected + P + 37, 59));
    CHECK(!memcmp(readback + 512, expected + P + 96, P - 96));
    checks += 5;

    /* A nofault copy may consume a prefix, which must not be replayed. */
    unsigned char *fault = mmap(NULL, 2 * P, PROT_READ | PROT_WRITE,
                               MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    CHECK(fault != MAP_FAILED);
    CHECK(mprotect(fault + P, P, PROT_NONE) == 0);
    errno = 0;
    CHECK(pread(fd, fault + P, P, 0) == -1 && errno == EFAULT);
    CHECK(pread(fd, fault + P / 2, P, 0) == P / 2);
    CHECK(!memcmp(fault + P / 2, expected, P / 2));
    memset(fault + P / 2, 0x9b, P / 2);
    CHECK(pwrite(fd, fault + P / 2, P, P) == P / 2);
    memset(expected + P, 0x9b, P / 2);
    verify(fd, 3 * P);
    errno = 0;
    CHECK(pwrite(fd, fault + P, P, 0) == -1 && errno == EFAULT);
    verify(fd, 3 * P);
    v[0] = (struct iovec){fault, 128};
    v[1] = (struct iovec){fault + P, 128};
    memset(fault, 0x63, 128);
    CHECK(pwritev(fd, v, 2, 2 * P) == 128);
    memset(expected + 2 * P, 0x63, 128);
    verify(fd, 3 * P);
    CHECK(preadv(fd, v, 2, 0) == 128);
    CHECK(!memcmp(fault, expected, 128));
    CHECK(munmap(fault, 2 * P) == 0);
    checks += 6;

    /* File-backed user buffers force staged alias handling. */
    unsigned char *mapped = mmap(NULL, 3 * P, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    CHECK(mapped != MAP_FAILED);
    CHECK(pread(fd, mapped + P, P, 0) == P);
    memcpy(expected + P, expected, P);
    verify(fd, 3 * P);
    CHECK(pwrite(fd, mapped, P, 2 * P) == P);
    memcpy(expected + 2 * P, expected, P);
    verify(fd, 3 * P);
    pid_t child = fork();
    CHECK(child >= 0);
    if (!child)
        _exit(memcmp(mapped, expected, 3 * P) != 0);
    int status;
    CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    CHECK(munmap(mapped, 3 * P) == 0);
    warm(fd);
    CHECK(fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, P, P) == 0);
    memset(expected + P, 0, P);
    verify(fd, 3 * P);
    CHECK(pwrite(fd, expected, P, P) == P);
    memcpy(expected + P, expected, P);
    warm(fd);
    CHECK(ftruncate(fd, 2 * P + 17) == 0);
    CHECK(pread(fd, readback, P, 2 * P) == 17);
    CHECK(!memcmp(readback, expected + 2 * P, 17));
    CHECK(ftruncate(fd, 3 * P) == 0);
    memset(expected + 2 * P + 17, 0, P - 17);
    verify(fd, 3 * P);
    checks += 3;

    /* One implementation and one hint generation serve every CPU. */
    cpu_set_t allowed, one;
    CHECK(sched_getaffinity(0, sizeof(allowed), &allowed) == 0);
    for (int cpu = 0; cpu != CPU_SETSIZE; ++cpu) {
        if (!CPU_ISSET(cpu, &allowed))
            continue;
        CPU_ZERO(&one);
        CPU_SET(cpu, &one);
        CHECK(sched_setaffinity(0, sizeof(one), &one) == 0);
        for (unsigned int i = 0; i != 32; ++i)
            verify(fd, 3 * P);
    }
    CHECK(sched_setaffinity(0, sizeof(allowed), &allowed) == 0);

    int syncfd = open(path, O_WRONLY | O_DSYNC);
    CHECK(syncfd >= 0);
    memset(expected + 7, 0x17, 53);
    CHECK(pwrite(syncfd, expected + 7, 53, 7) == 53);
    CHECK(close(syncfd) == 0);
    verify(fd, 3 * P);
    int appendfd = open(path, O_WRONLY | O_APPEND);
    CHECK(appendfd >= 0);
    CHECK(write(appendfd, expected + 3 * P, 257) == 257);
    CHECK(close(appendfd) == 0);
    verify(fd, 3 * P + 257);

    /* Cached writes still update old timestamps after the no-change test.
     * stat() also exercises files whose ctime has been queried. */
    struct timespec oldtime[2] = {{0, UTIME_OMIT}, {1577836800, 123456789}};
    struct stat before, after;
    CHECK(futimens(fd, oldtime) == 0);
    CHECK(fstat(fd, &before) == 0);
    CHECK(pwrite(fd, expected, 1, 0) == 1);
    CHECK(fstat(fd, &after) == 0);
    CHECK(after.st_mtim.tv_sec > oldtime[1].tv_sec);
    CHECK(after.st_ctim.tv_sec > before.st_ctim.tv_sec ||
          (after.st_ctim.tv_sec == before.st_ctim.tv_sec &&
           after.st_ctim.tv_nsec >= before.st_ctim.tv_nsec));
    checks++;

    /* Request-local limit checks may truncate this iterator before copying. */
    child = fork();
    CHECK(child >= 0);
    if (!child) {
        struct rlimit limit = {P + 128, P + 128};
        if (setrlimit(RLIMIT_FSIZE, &limit) ||
            pwrite(fd, expected + P, P, P) != 128)
            _exit(1);
        _exit(0);
    }
    CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    verify(fd, 3 * P + 257);

    /* The write checks must still clear set-id bits for an unprivileged writer. */
    if (geteuid() == 0) {
        int flags, immutable;
        CHECK(ioctl(fd, FS_IOC_GETFLAGS, &flags) == 0);
        immutable = flags | FS_IMMUTABLE_FL;
        CHECK(ioctl(fd, FS_IOC_SETFLAGS, &immutable) == 0);
        errno = 0;
        ssize_t denied = pwrite(fd, expected, 1, 0);
        int denied_errno = errno;
        CHECK(ioctl(fd, FS_IOC_SETFLAGS, &flags) == 0);
        CHECK(denied == -1 && denied_errno == EPERM);
        checks++;
        CHECK(fchmod(fd, 06755) == 0);
        child = fork();
        CHECK(child >= 0);
        if (!child) {
            if (setgid(65534) || setuid(65534) || pwrite(fd, expected, 1, 0) != 1)
                _exit(1);
            _exit(0);
        }
        CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
        struct stat st;
        CHECK(fstat(fd, &st) == 0);
        CHECK(!(st.st_mode & (S_ISUID | S_ISGID)));
        checks++;
    }
    CHECK(fsync(fd) == 0);
    CHECK(unlink(path) == 0);
    CHECK(close(fd) == 0);

    /* Leave hints to unlinked inodes, then access fresh files and cookies. */
    for (unsigned int i = 0; i != 128; ++i) {
        CHECK(snprintf(path, sizeof(path), "%s/p11-reuse-XXXXXX", argv[1]) < (int)sizeof(path));
        fd = mkstemp(path);
        CHECK(fd >= 0);
        memset(expected, (unsigned char)i, P);
        CHECK(pwrite(fd, expected, P, 0) == P);
        verify(fd, P);
        verify(fd, P);
        CHECK(unlink(path) == 0);
        CHECK(close(fd) == 0);
    }
    printf("{\"test\":\"single_page_semantics\",\"result\":\"PASS\",\"checks\":%u}\n", checks);
    return 0;
}
