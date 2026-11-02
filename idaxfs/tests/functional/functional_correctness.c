/* Observable POSIX semantics and synchronized concurrent I/O on a mounted FS. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/falloc.h>
#include <pthread.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include <unistd.h>

enum { P = 4096, LANES = 8, TURNS = 512, WIDTH = 32, APPENDS = 128, RECORD = 64 };
static int file;
static unsigned char *mapped;
static pthread_barrier_t barrier;

static void wait_barrier(void)
{
    int rc = pthread_barrier_wait(&barrier);
    assert(rc == 0 || rc == PTHREAD_BARRIER_SERIAL_THREAD);
}

static unsigned char value(int lane, int turn)
{
    return (lane * 31 + turn) % 251 + 1;
}

static void *mixed_worker(void *arg)
{
    int lane = (intptr_t)arg;
    unsigned char bytes[WIDTH];
    for (int turn = 0; turn < TURNS; turn++) {
        memset(bytes, value(lane, turn), sizeof(bytes));
        wait_barrier();
        if (lane & 1)
            memcpy(mapped + lane * WIDTH, bytes, sizeof(bytes));
        else
            assert(pwrite(file, bytes, sizeof(bytes), lane * WIDTH) == sizeof(bytes));
        wait_barrier();
        wait_barrier();
    }
    return NULL;
}

static void mixed(void)
{
    file = open("mixed", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(file >= 0);
    unsigned char bytes[P] = {0}, got[P];
    assert(write(file, bytes, P) == P);
    mapped = mmap(NULL, P, PROT_READ | PROT_WRITE, MAP_SHARED, file, 0);
    assert(mapped != MAP_FAILED);
    assert(!pthread_barrier_init(&barrier, NULL, LANES + 1));
    pthread_t workers[LANES];
    for (intptr_t lane = 0; lane < LANES; lane++)
        assert(!pthread_create(&workers[lane], NULL, mixed_worker, (void *)lane));
    for (int turn = 0; turn < TURNS; turn++) {
        wait_barrier();
        wait_barrier();
        for (int lane = 0; lane < LANES; lane++)
            memset(bytes + lane * WIDTH, value(lane, turn), WIDTH);
        assert(pread(file, got, P, 0) == P);
        assert(!memcmp(got, bytes, P));
        assert(!memcmp(mapped, bytes, P));
        if (turn % 31 == 0)
            assert(!fsync(file));
        wait_barrier();
    }
    for (int lane = 0; lane < LANES; lane++)
        assert(!pthread_join(workers[lane], NULL));
    assert(!pthread_barrier_destroy(&barrier));
    assert(!msync(mapped, P, MS_SYNC));
    assert(!munmap(mapped, P));
    assert(!close(file));
    assert(!unlink("mixed"));
}

static void *append_worker(void *arg)
{
    uint32_t lane = (uintptr_t)arg;
    int fd = open("append", O_WRONLY | O_APPEND);
    assert(fd >= 0);
    for (uint32_t turn = 0; turn < APPENDS; turn++) {
        unsigned char bytes[RECORD];
        memset(bytes, value(lane, turn), RECORD);
        memcpy(bytes, &lane, sizeof(lane));
        memcpy(bytes + sizeof(lane), &turn, sizeof(turn));
        assert(write(fd, bytes, RECORD) == RECORD);
    }
    assert(!close(fd));
    return NULL;
}

static void append(void)
{
    int fd = open("append", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(fd >= 0);
    pthread_t workers[LANES];
    for (uintptr_t lane = 0; lane < LANES; lane++)
        assert(!pthread_create(&workers[lane], NULL, append_worker, (void *)lane));
    for (int lane = 0; lane < LANES; lane++)
        assert(!pthread_join(workers[lane], NULL));
    assert(!fsync(fd));
    assert(lseek(fd, 0, SEEK_END) == LANES * APPENDS * RECORD);
    unsigned char seen[LANES][APPENDS] = {{0}};
    for (int i = 0; i < LANES * APPENDS; i++) {
        unsigned char got[RECORD]; uint32_t lane, turn;
        assert(pread(fd, got, RECORD, i * RECORD) == RECORD);
        memcpy(&lane, got, sizeof(lane)); memcpy(&turn, got + sizeof(lane), sizeof(turn));
        assert(lane < LANES && turn < APPENDS && !seen[lane][turn]);
        seen[lane][turn] = 1;
        for (int j = 2 * sizeof(uint32_t); j < RECORD; j++)
            assert(got[j] == value(lane, turn));
    }
    assert(!close(fd)); assert(!unlink("append"));
}

static void namespace_and_sparse(void)
{
    assert(!mkdir("sub", 0700));
    int fd = open("sub/data", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(fd >= 0);
    unsigned char bytes[4 * P], got[4 * P];
    memset(bytes, 0x31, sizeof(bytes));
    assert(write(fd, bytes, sizeof(bytes)) == sizeof(bytes));
    assert(!link("sub/data", "hard"));
    assert(!symlink("sub/data", "sym"));
    struct stat st; assert(!stat("hard", &st) && st.st_nlink == 2);
    int alias = open("sym", O_RDWR); assert(alias >= 0);
    assert(!fchmod(fd, 0640));
    assert(!fstat(alias, &st) && (st.st_mode & 0777) == 0640);
    assert(readlink("sym", (char *)got, sizeof(got)) == 8 && !memcmp(got, "sub/data", 8));
    assert(!fsetxattr(fd, "user.p07", "value", 5, 0));
    assert(fgetxattr(alias, "user.p07", got, sizeof(got)) == 5 && !memcmp(got, "value", 5));
    assert(!fremovexattr(fd, "user.p07"));
    errno = 0; assert(fgetxattr(fd, "user.p07", got, sizeof(got)) < 0 && errno == ENODATA);
    int target = open("replace", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(target >= 0 && write(target, "old", 3) == 3);
    assert(!rename("sub/data", "replace"));
    assert(pread(target, got, 3, 0) == 3 && !memcmp(got, "old", 3));
    assert(!close(target));
    assert(!unlink("hard")); assert(!unlink("replace")); assert(!unlink("sym"));
    assert(!fstat(fd, &st) && st.st_nlink == 0);
    assert(pwrite(alias, "live", 4, 17) == 4);
    memcpy(bytes + 17, "live", 4);
    assert(pread(fd, got, sizeof(got), 0) == sizeof(got) && !memcmp(got, bytes, sizeof(got)));
    assert(!fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, P, P));
    memset(bytes + P, 0, P);
    assert(!ftruncate(fd, 2 * P + 19)); assert(!ftruncate(fd, sizeof(bytes)));
    memset(bytes + 2 * P + 19, 0, sizeof(bytes) - 2 * P - 19);
    assert(pread(fd, got, sizeof(got), 0) == sizeof(got) && !memcmp(got, bytes, sizeof(got)));
    assert(!fsync(alias)); assert(!close(alias)); assert(!close(fd));
    assert(!rmdir("sub"));
    fd = open("sparse", O_CREAT | O_EXCL | O_RDWR, 0600); assert(fd >= 0);
    assert(pwrite(fd, "tail", 4, 32 * P + 13) == 4);
    assert(!fstat(fd, &st) && st.st_size == 32 * P + 17);
    memset(bytes, 0, sizeof(bytes));
    assert(pread(fd, got, sizeof(got), 8 * P) == sizeof(got) && !memcmp(got, bytes, sizeof(got)));
    assert(lseek(fd, 0, SEEK_DATA) == 32 * P);
    assert(lseek(fd, 0, SEEK_HOLE) == 0);
    assert(!fsync(fd)); assert(!close(fd)); assert(!unlink("sparse"));
}

static void fork_alias(void)
{
    int fd = open("fork", O_CREAT | O_EXCL | O_RDWR, 0600); assert(fd >= 0);
    unsigned char bytes[P]; memset(bytes, 0x25, P); assert(write(fd, bytes, P) == P);
    unsigned char *shared = mmap(NULL, P, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    unsigned char *private = mmap(NULL, P, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0);
    assert(shared != MAP_FAILED && private != MAP_FAILED);
    private[3] = 0x44;
    pid_t pid = fork(); assert(pid >= 0);
    if (!pid) {
        shared[17] = 0x67;
        private[3] = 0x55;
        assert(!msync(shared, P, MS_SYNC));
        _exit(0);
    }
    int status; assert(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && !WEXITSTATUS(status));
    assert(shared[17] == 0x67 && private[3] == 0x44);
    assert(pread(fd, bytes, P, 0) == P && bytes[17] == 0x67 && bytes[3] == 0x25);
    assert(!munmap(shared, P)); assert(!munmap(private, P));
    assert(!close(fd)); assert(!unlink("fork"));
}

static atomic_int churn_done;
static int churn_fd;

static void *churn_reader(void *arg)
{
    unsigned char expected[P], got[P];
    memset(expected, 0xa7, P);
    unsigned long reads = 0;
    (void)arg;
    while (!atomic_load_explicit(&churn_done, memory_order_acquire)) {
        assert(pread(churn_fd, got, P, reads % 8 * P) == P);
        assert(!memcmp(got, expected, P));
        reads++;
    }
    return (void *)reads;
}

static unsigned churn(unsigned rounds)
{
    unsigned char bytes[P], got[P];
    struct statvfs before, after;
    assert(!statvfs(".", &before));
    churn_fd = open("churn-reader", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(churn_fd >= 0);
    memset(bytes, 0xa7, P);
    for (int i = 0; i < 8; i++)
        assert(write(churn_fd, bytes, P) == P);
    assert(!fsync(churn_fd));
    pthread_t readers[4];
    for (int i = 0; i < 4; i++)
        assert(!pthread_create(&readers[i], NULL, churn_reader, NULL));
    for (unsigned i = 0; i < rounds; i++) {
        memset(bytes, i % 251, P);
        int fd = open("churn", O_CREAT | O_EXCL | O_RDWR, 0600);
        if (fd < 0) { fprintf(stderr, "churn create failed at %u: %s\n", i, strerror(errno)); abort(); }
        assert(write(fd, bytes, P) == P);
        if (i & 1) {
            unsigned char *alias = mmap(NULL, P, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
            assert(alias != MAP_FAILED);
            alias[17] ^= 0x80;
            bytes[17] ^= 0x80;
            assert(!munmap(alias, P));
        }
        assert(pread(fd, got, P, 0) == P && !memcmp(got, bytes, P));
        assert(!unlink("churn")); assert(!close(fd));
    }
    atomic_store_explicit(&churn_done, 1, memory_order_release);
    unsigned long read_ops = 0;
    for (int i = 0; i < 4; i++) {
        void *count;
        assert(!pthread_join(readers[i], &count));
        read_ops += (unsigned long)count;
    }
    assert(read_ops > 0);
    assert(!close(churn_fd)); assert(!unlink("churn-reader"));
    for (int attempt = 0; attempt < 200; attempt++) {
        assert(!statvfs(".", &after));
        if (after.f_ffree + 512 >= before.f_ffree && after.f_bfree + 512 >= before.f_bfree)
            break;
        usleep(10000);
    }
    printf("P07_CHURN {\"validated_reads\":%lu,\"mmap_cycles\":%u,\"free_inodes_before\":%lu,\"free_inodes_after\":%lu,\"free_blocks_before\":%lu,\"free_blocks_after\":%lu}\n",
           read_ops, rounds / 2, (unsigned long)before.f_ffree, (unsigned long)after.f_ffree,
           (unsigned long)before.f_bfree, (unsigned long)after.f_bfree);
    assert(after.f_ffree + 512 >= before.f_ffree && after.f_bfree + 512 >= before.f_bfree);
    return rounds;
}

int main(int argc, char **argv)
{
    assert(argc == 2 || argc == 3);
    char root[1024]; snprintf(root, sizeof(root), "%s/p07-functional", argv[1]);
    assert(!mkdir(root, 0700)); assert(!chdir(root));
    namespace_and_sparse();
    fork_alias();
    mixed();
    append();
    unsigned rounds = churn(argc == 3 ? strtoul(argv[2], NULL, 10) : 6000);
    int dir = open(".", O_RDONLY | O_DIRECTORY); assert(dir >= 0 && !fsync(dir) && !close(dir));
    assert(!chdir("..")); assert(!rmdir("p07-functional"));
    printf("P07_FUNCTIONAL {\"result\":\"PASS\",\"mixed_threads\":%d,\"mixed_rounds\":%d,\"append_records\":%d,\"inode_churn\":%u,\"namespace\":true,\"xattr\":true,\"sparse\":true,\"fork_alias\":true}\n", LANES, TURNS, LANES * APPENDS, rounds);
    return 0;
}
