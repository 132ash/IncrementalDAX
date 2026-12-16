#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <string.h>

#define SIZE (4 << 20)
#define CHECK(x) do { if (!(x)) { perror(#x); return 1; } } while (0)

static int check_file(const char *name, int dax, char first, char rest, char replace) {
    int fd = open(name, O_RDWR);
    CHECK(fd >= 0);
    struct statx st;
    CHECK(statx(fd, "", AT_EMPTY_PATH, STATX_BASIC_STATS, &st) == 0);
    CHECK(st.stx_size == SIZE);
    CHECK((!!(st.stx_attributes & STATX_ATTR_DAX)) == dax);
    char *p = mmap(NULL, SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    CHECK(p != MAP_FAILED);
    for (int i = 0; i < SIZE; ++i) {
        CHECK(p[i] == (i == 0 ? first : rest));
    }
    p[0] = replace;
    CHECK(msync(p, 4096, MS_SYNC) == 0);
    CHECK(munmap(p, SIZE) == 0);
    CHECK(fsync(fd) == 0);
    char byte;
    CHECK(pread(fd, &byte, 1, 0) == 1 && byte == replace);
    printf("file=%s dax=%d bytes=%d inherited=%c written=%c\n", name, dax, SIZE, first, replace);
    CHECK(close(fd) == 0);
    return 0;
}

int main(int argc, char **argv) {
    CHECK(argc == 4);
    CHECK(chdir("/mnt") == 0);
    int dax = atoi(argv[1]);
    char prior = argv[2][0], branch = argv[3][0];
    if (prior == '0') {
        int fd = open("generated", O_CREAT | O_RDWR | O_EXCL, 0600);
        CHECK(fd >= 0);
        char page[4096];
        memset(page, 'R', sizeof(page));
        for (size_t i = 0; i < SIZE; i += sizeof(page))
            CHECK(write(fd, page, sizeof(page)) == sizeof(page));
        CHECK(fsync(fd) == 0 && close(fd) == 0);
    }
    CHECK(check_file("base", dax, prior == '0' ? 'B' : prior, 'B', branch) == 0);
    CHECK(check_file("generated", dax, prior == '0' ? 'R' : prior, 'R', branch) == 0);
    return 0;
}
