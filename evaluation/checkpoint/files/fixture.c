// SPDX-License-Identifier: GPL-2.0-only
// Shared regular-file diagnostic for a private test directory in a guest.
#define _GNU_SOURCE
#define OPENSSL_API_COMPAT 0x10100000L
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <openssl/sha.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define M (1UL << 20)
#define P 4096UL
#define REQUIRE(expr) do { if (!(expr)) { fprintf(stderr, "line %d: %s (%s)\n", \
        __LINE__, #expr, strerror(errno)); exit(1); } } while (0)

static unsigned long ns(void)
{
    struct timespec t;
    REQUIRE(!clock_gettime(CLOCK_MONOTONIC, &t));
    return 1000000000UL * t.tv_sec + t.tv_nsec;
}

// SplitMix64 output permutation on independent (version, word index) inputs.
static uint64_t mix(uint64_t x)
{
    x += 0x9e3779b97f4a7c15ULL;
    x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
    x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
}

static void fill(void *buffer, size_t off, size_t len, unsigned version)
{
    uint64_t *words = buffer;
    REQUIRE(!((len | off) % 8));
    for (size_t i = 0; i < len / 8; i++)
        words[i] = mix((0x2026121900000000ULL + ((uint64_t)version << 32)) + off / 8 + i);
}

static unsigned char scratch[M] __attribute__((aligned(P)));
static void create(const char *path, size_t len, const char *type, unsigned version)
{
    int fd = open(path, O_CREAT | O_EXCL | O_RDWR, 0640);
    REQUIRE(fd >= 0 && !fchmod(fd, 0640));
    if (!strcmp(type, "hole")) {
        REQUIRE(!ftruncate(fd, len));
    } else {
        for (size_t off = 0; off < len; off += M) {
            if (strcmp(type, "zero"))
                fill(scratch, off, M, version);
            REQUIRE(write(fd, scratch, M) == M);
        }
    }
    REQUIRE(!fsync(fd));
    if (!version)
        REQUIRE(!posix_fadvise(fd, 0, len, POSIX_FADV_DONTNEED));
    REQUIRE(!close(fd));
}

static void digest(SHA256_CTX *ctx)
{
    unsigned char bytes[SHA256_DIGEST_LENGTH];
    REQUIRE(SHA256_Final(bytes, ctx));
    for (size_t i = 0; i < sizeof(bytes); i++)
        printf("%02x", bytes[i]);
}

/* The caller supplies the exact permutation used by the Python diagnostic.
 * Fault in the destination and parse all offsets before opening the file. */
static void timed(const char *path, const char *method, const char *csv)
{
    enum { N = 1024 };
    const size_t length = N * P;
    size_t offset[N];
    unsigned char seen[N] = {0}, *data, *view = NULL;
    int mapped = !strcmp(method, "mmap");
    REQUIRE(mapped || !strcmp(method, "pread"));
    REQUIRE(!posix_memalign((void **)&data, P, length));
    memset(data, 0, length);
    for (int j = 0; j < N; j++) {
        char *end;
        unsigned long i = strtoul(csv, &end, 10);
        REQUIRE(end > csv && *end == (j == N - 1 ? '\0' : ','));
        REQUIRE(i < N && !seen[i]);
        seen[i] = 1;
        offset[j] = i * P;
        csv = end + 1;
    }
    unsigned long a = ns();
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    REQUIRE(fd >= 0);
    unsigned long b = ns();
    if (mapped) {
        view = mmap(NULL, length, PROT_READ, MAP_SHARED, fd, 0);
        REQUIRE(view != MAP_FAILED);
    }
    unsigned long start = ns(), first = 0;
    for (int j = 0; j < N; j++) {
        size_t off = offset[j];
        if (mapped)
            memcpy(data + off, view + off, P);
        else
            REQUIRE(pread(fd, data + off, P, off) == P);
        if (!j)
            first = ns();
    }
    unsigned long end = ns();
    if (mapped)
        REQUIRE(!munmap(view, length));
    REQUIRE(!close(fd));
    unsigned long close_end = ns();
    printf("{\"open_ns\":%lu,\"map_ns\":%lu,\"first_ns\":%lu,\"elapsed_ns\":%lu,"
           "\"close_ns\":%lu,\"total_ns\":%lu,\"hashes\":[",
           b-a, mapped ? start-b : 0, first-start, end-start, close_end-end, close_end-a);
    size_t edges[] = {0, M, 3*M, 4*M};
    for (int k = 0; k < 3; k++) {
        SHA256_CTX ctx;
        REQUIRE(SHA256_Init(&ctx) && SHA256_Update(&ctx, data + edges[k], edges[k+1] - edges[k]));
        printf("%s\"", k ? "," : "");
        digest(&ctx);
        printf("\"");
    }
    puts("]}");
    free(data);
}

// Validate every byte. The verifier outside the VM builds the expected digests.
static void scan(int fd, size_t len)
{
    size_t edges[] = {0, len / 4, len * 3 / 4, len};
    unsigned long begin = ns(), first = 0, times[3];
    SHA256_CTX ctx[3];
    for (int part = 0; part < 3; part++) {
        REQUIRE(SHA256_Init(&ctx[part]));
        unsigned long start = ns();
        for (size_t off = edges[part]; off < edges[part + 1]; off += M) {
            REQUIRE(pread(fd, scratch, M, off) == M);
            if (!off)
                first = ns() - begin;
            REQUIRE(SHA256_Update(&ctx[part], scratch, M));
        }
        times[part] = ns() - start;
    }
    printf("\"first_ns\":%lu,\"read_ns\":[%lu,%lu,%lu],\"hashes\":[",
           first, times[0], times[1], times[2]);
    for (int part = 0; part < 3; part++) {
        printf("%s\"", part ? "," : "");
        digest(&ctx[part]);
        printf("\"");
    }
    printf("],");
}

static unsigned long allocated(const char *path)
{
    struct stat st;
    if (stat(path, &st)) {
        REQUIRE(errno == ENOENT);
        return 0;
    }
    return st.st_blocks * 512UL;
}

static void probe(int fd, size_t len)
{
    size_t mid = len / 2;
    size_t offsets[] = {mid, 0, len - P, mid - P, mid + P};
    printf("\"probe\":[");
    for (int i = 0; i < 5; i++) {
        SHA256_CTX ctx;
        REQUIRE(pread(fd, scratch, P, offsets[i]) == P);
        REQUIRE(SHA256_Init(&ctx) && SHA256_Update(&ctx, scratch, P));
        printf("%s\"", i ? "," : "");
        digest(&ctx);
        printf("\"");
    }
    printf("],");
}

int main(int argc, char **argv)
{
    REQUIRE(argc >= 4 && argc <= 6);
    const char *op = argv[1], *path = argv[2];
    size_t len = strtoul(argv[3], NULL, 10) * M;
    REQUIRE(len >= 4 * M && len <= 512 * M && !(len % (4 * M)));
#define IS(s) (!strcmp(op, s))
    if (IS("timed")) {
        REQUIRE(argc == 6 && len == 4 * M);
        timed(path, argv[4], argv[5]);
        return 0;
    }
    if (IS("make") || IS("zero") || IS("hole") || IS("buffer")) {
        create(path, len, op, IS("buffer") ? (argc == 5 ? atoi(argv[4]) : 1) : 0);
        return 0;
    }
    int read_only = IS("read") || IS("probe");
    int fresh = IS("new");
    int mapping = IS("mmap");
    int small = IS("partial") || IS("page") || IS("edges") || IS("open");
    int shifted = IS("shift");
    int random = IS("random");
    int unsynced = argc == 6 && !strcmp(argv[5], "dirty");
    const char *upper = argc == 6 && !unsynced ? argv[5] : NULL;
    size_t amount = len / 2, start = len / 4, step = M;
    if (IS("4k") || random) step = P;
    else if (IS("256k")) step = M / 4;
    else if (IS("fill") || mapping || fresh) {
        start = 0;
        amount = len;
        step = fresh ? M : P;
    } else if (small) {
        start = len / 2;
        amount = step = P;
        if (IS("partial")) { start += 2016; amount = step = 64; }
        if (IS("open")) amount = 0;
        if (IS("edges")) { start = 0; amount = 2 * P; }
    } else REQUIRE(read_only || IS("1m") || shifted);
    start += shifted;
    size_t count = amount / step;
    uint32_t *order = NULL;
    if (random) {
        order = calloc(count, sizeof(*order));
        REQUIRE(order);
        for (size_t i = 0; i < count; i++) {
            size_t j = mix(i + 20261219) % (i + 1);
            order[i] = order[j];
            order[j] = i;
        }
    }
    unsigned char *src = NULL;
    if (!read_only && amount) {
        REQUIRE(argc >= 5);
        int input = open(argv[4], O_RDONLY);
        struct stat buf;
        REQUIRE(input >= 0 && !fstat(input, &buf) && (size_t)buf.st_size >= amount);
        src = mmap(NULL, amount, PROT_READ, MAP_SHARED, input, 0);
        REQUIRE(src != MAP_FAILED && !close(input));
    }
    struct stat st;
    struct rusage pre, post;
    unsigned long cuts[4] = {0}, ms = 0;
    if (upper) cuts[0] = allocated(upper);
    unsigned long a = ns();
    int fd = open(path, read_only ? O_RDONLY : O_RDWR | (fresh ? O_CREAT | O_EXCL : 0), 0640);
    REQUIRE(fd >= 0);
    unsigned long b = ns();
    if (upper) cuts[1] = allocated(upper);
    unsigned char *map = NULL;
    REQUIRE(!getrusage(RUSAGE_SELF, &pre));
    unsigned long c = ns();
    if (read_only) {
        printf("{");
        if (IS("probe")) probe(fd, len);
        else scan(fd, len);
    } else if (mapping) {
        map = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        REQUIRE(map != MAP_FAILED);
        for (size_t i = 0; i < len; i += P)
            memcpy(map + i, src + i, P);
    } else {
        for (size_t i = 0; i < count; i++) {
            size_t pos = (random ? order[i] : i) * step;
            size_t off = IS("edges") && i ? len - P : start + pos;
            REQUIRE(pwrite(fd, src + pos, step, off) == (ssize_t)step);
        }
    }
    unsigned long d = ns();
    REQUIRE(!getrusage(RUSAGE_SELF, &post));
    if (upper) cuts[2] = allocated(upper);
    unsigned long e = ns();
    if (mapping) {
        REQUIRE(!msync(map, len, MS_SYNC));
        ms = ns() - e;
    }
    if (!read_only && amount && !unsynced) REQUIRE(!fsync(fd));
    unsigned long f = ns();
    if (upper) cuts[3] = allocated(upper);
    if (mapping) REQUIRE(!munmap(map, len));
    REQUIRE(!fstat(fd, &st) && S_ISREG(st.st_mode) && (size_t)st.st_size == len);
    unsigned long g = ns();
    REQUIRE(!close(fd));
    unsigned long h = ns();
    if (!read_only)
        printf("{\"calls\":%zu,\"bytes\":%zu,\"cuts\":[%lu,%lu,%lu,%lu],",
               count, amount, cuts[0], cuts[1], cuts[2], cuts[3]);
    printf("\"ino\":%lu,\"mode\":%u,\"size\":%ld,\"blocks\":%ld,"
           "\"open_ns\":%lu,\"io_ns\":%lu,\"msync_ns\":%lu,\"fsync_ns\":%lu,"
           "\"close_ns\":%lu,\"total_ns\":%lu,\"minor\":%ld,\"major\":%ld}\n",
           st.st_ino, st.st_mode & 07777, st.st_size, st.st_blocks,
           b-a, d-c, ms, f-e-ms, h-g, h-a, post.ru_minflt-pre.ru_minflt, post.ru_majflt-pre.ru_majflt);
    return 0;
}
