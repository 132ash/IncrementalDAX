/* Guest-only counts for the fixed HF model. Read PFNs only after mincore
 * confirms both files were already resident. Never print raw addresses. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

enum { PAGE = 4096, SIZE = 267832558, N = (SIZE + PAGE - 1) / PAGE };
static uint64_t ids[2 * N];
static unsigned char residency[N];

static int compare(const void *a, const void *b) {
    uint64_t left = *(const uint64_t *)a, right = *(const uint64_t *)b;
    return (left > right) - (left < right);
}

int main(int argc, char **argv) {
    assert(argc == 2 && sysconf(_SC_PAGESIZE) == PAGE);
    int initial = !strcmp(argv[1], "initial");
    int verify = !strcmp(argv[1], "after_cmp");
    const char *paths[] = {"/mnt/src", "/mnt/dst"};
    unsigned char *maps[2];
    printf("%s", argv[1]);
    for (int i = 0; i < (initial ? 1 : 2); i++) {
        int fd = open(paths[i], O_RDONLY);
        struct stat st;
        assert(fd >= 0 && !fstat(fd, &st) && st.st_size == SIZE);
        if (initial) {
            assert(!fsync(fd));
            assert(!posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED));
        }
        maps[i] = mmap(NULL, SIZE, PROT_READ, MAP_SHARED, fd, 0);
        assert(maps[i] != MAP_FAILED && !mincore(maps[i], SIZE, residency));
        int resident = 0;
        for (int j = 0; j < N; j++)
            resident += residency[j] & 1;
        printf(" %s_pages=%d", i ? "dst" : "src", resident);
        assert(!initial || !resident);
        assert(!verify || resident == N);
        close(fd);
    }
    if (verify) {
        int pagemap = open("/proc/self/pagemap", O_RDONLY);
        assert(pagemap >= 0);
        for (int i = 0; i < 2; i++) {
            for (int j = 0; j < N; j++)
                (void)*(volatile unsigned char *)(maps[i] + j * PAGE);
            off_t offset = ((uintptr_t)maps[i] / PAGE) * 8;
            assert(pread(pagemap, ids + i * N, N * 8, offset) == N * 8);
        }
        for (int j = 0; j < 2 * N; j++) {
            assert(ids[j] >> 63);
            ids[j] &= (1ULL << 55) - 1;
            assert(ids[j]);
        }
        qsort(ids, 2 * N, sizeof(ids[0]), compare);
        int distinct = 1;
        for (int j = 1; j < 2 * N; j++)
            distinct += ids[j] != ids[j - 1];
        printf(" distinct_guest_pfns=%d", distinct);
    }
    puts("");
    return 0;
}
