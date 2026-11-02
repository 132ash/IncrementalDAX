#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "uapi.h"

enum { CHUNKS = 40000, FILES = 320, PAGE_BYTES = 4096, STRIDE = 64 * 4096 };

static void pattern(uint64_t *page, unsigned index)
{
    for (unsigned j = 0; j < PAGE_BYTES / sizeof(*page); j++)
        page[j] = UINT64_C(0xcafe000000000000) | (uint64_t)index << 16 | j;
}

static void verify(int fd, unsigned index, off_t offset)
{
    uint64_t page[PAGE_BYTES / 8], expected[PAGE_BYTES / 8];
    pattern(expected, index);
    assert(pread(fd, page, sizeof(page), offset) == sizeof(page));
    for (unsigned j = 0; j < PAGE_BYTES / sizeof(*page); j++)
        assert(page[j] == expected[j]);
}

int main(int argc, char **argv)
{
    assert(argc == 3);
    int root = open(argv[1], O_RDONLY | O_DIRECTORY);
    int control = open("/dev/idax-control", O_RDWR);
    assert(root >= 0 && control >= 0);
    int sparse = openat(root, "p10-sparse-metadata", O_CREAT | O_EXCL | O_RDWR, 0600);
    assert(sparse >= 0);
    uint64_t page[PAGE_BYTES / 8];
    for (unsigned i = 0; i < CHUNKS; i++) {
        pattern(page, i);
        assert(pwrite(sparse, page, sizeof(page), (off_t)i * STRIDE) == sizeof(page));
    }
    assert(!fsync(sparse));
    int fds[FILES];
    for (unsigned i = 0; i < FILES; i++) {
        char name[64];
        snprintf(name, sizeof(name), "p10-metadata-%u", i);
        fds[i] = openat(root, name, O_CREAT | O_EXCL | O_RDWR, 0600);
        assert(fds[i] >= 0);
        pattern(page, CHUNKS + i);
        assert(pwrite(fds[i], page, sizeof(page), 0) == sizeof(page));
        assert(!fsync(fds[i]));
    }
    struct idax_cache_stats stats = {.id = strtoul(argv[2], NULL, 10)};
    for (unsigned pass = 0; pass < 3; pass++) {
        for (unsigned i = 0; i < CHUNKS; i++)
            verify(sparse, i, (off_t)i * STRIDE);
        for (unsigned i = 0; i < FILES; i++)
            verify(fds[i], CHUNKS + i, 0);
        assert(!ioctl(control, IDAX_CACHE_STATS, &stats));
        assert(stats.file_chunks >= CHUNKS + FILES);
        assert(stats.file_entries >= FILES + 1);
        assert(stats.cache_metadata_bytes > (16U << 20));
        printf("{\"test\":\"metadata_growth\",\"pass\":%u,\"file_entries\":%llu,\"file_chunks\":%llu,\"state_chunks\":%llu,\"cache_metadata_bytes\":%llu,\"private_metadata_bytes\":%llu,\"sparse_logical_bytes\":%llu,\"data_pages\":%u,\"verified\":true}\n",
               pass, stats.file_entries, stats.file_chunks, stats.state_chunks,
               stats.cache_metadata_bytes, stats.private_metadata_bytes,
               (unsigned long long)(CHUNKS - 1) * STRIDE + PAGE_BYTES, CHUNKS + FILES);
        fflush(stdout);
    }
    const uint64_t entries_before = stats.file_entries;
    const uint64_t chunks_before = stats.file_chunks;
    assert(!unlinkat(root, "p10-sparse-metadata", 0));
    for (unsigned i = 0; i < FILES; i++) {
        char name[64];
        snprintf(name, sizeof(name), "p10-metadata-%u", i);
        assert(!unlinkat(root, name, 0));
    }
    /* Open unlinked files still retain correct cache identities. */
    verify(sparse, CHUNKS - 1, (off_t)(CHUNKS - 1) * STRIDE);
    assert(!close(sparse));
    for (unsigned i = 0; i < FILES; i++)
        assert(!close(fds[i]));
    for (unsigned attempt = 0; attempt < 100; attempt++) {
        usleep(100000);
        assert(!ioctl(control, IDAX_CACHE_STATS, &stats));
        if (stats.file_entries + FILES + 1 <= entries_before &&
            stats.file_chunks + CHUNKS + FILES <= chunks_before)
            break;
    }
    assert(stats.file_entries + FILES + 1 <= entries_before);
    assert(stats.file_chunks + CHUNKS + FILES <= chunks_before);
    printf("{\"test\":\"metadata_inode_gc\",\"entries_before\":%llu,\"entries_after\":%llu,\"chunks_before\":%llu,\"chunks_after\":%llu,\"verified\":true}\n",
           (unsigned long long)entries_before, stats.file_entries,
           (unsigned long long)chunks_before, stats.file_chunks);
    assert(!close(root) && !close(control));
    return 0;
}
