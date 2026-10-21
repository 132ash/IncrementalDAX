/* Environment smoke test only: stock ext4 over virtio-pmem, not A9 acceptance. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

static void require(int ok, const char *what)
{
    if (!ok) {
        fprintf(stderr, "FAIL: %s (%s)\n", what, strerror(errno));
        exit(1);
    }
}

int main(void)
{
    struct statx st;
    char buffer[8192];
    int fd = open("/mnt/payload", O_RDONLY);
    require(fd >= 0, "open payload");
    require(statx(fd, "", AT_EMPTY_PATH, STATX_BASIC_STATS, &st) == 0, "statx");
    require((st.stx_attributes_mask & STATX_ATTR_DAX) &&
            (st.stx_attributes & STATX_ATTR_DAX), "active inode DAX");
    require(pread(fd, buffer, sizeof(buffer), 0) == sizeof(buffer), "read two pages");
    for (size_t i = 0; i < sizeof(buffer); i++)
        require(buffer[i] == (i < 4096 ? 'A' : 'B'), "read bytes");
    const char *mapped = mmap(NULL, sizeof(buffer), PROT_READ, MAP_SHARED, fd, 0);
    require(mapped != MAP_FAILED, "mmap");
    close(fd);
    require(memcmp(buffer, mapped, sizeof(buffer)) == 0, "fault bytes after fd close");
    require(munmap((void *)mapped, sizeof(buffer)) == 0, "munmap");
    puts("PAYLOAD_PASS: STATX_ATTR_DAX, read, MAP_SHARED, fd-close");
    return 0;
}
