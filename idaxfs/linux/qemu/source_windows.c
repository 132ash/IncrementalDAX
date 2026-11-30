/* Source-window presence scan. Reads pagemap metadata, never file body. */
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>

int idax_source_windows(int pid, uint64_t address, uint64_t length,
                       uint64_t file_offset, unsigned char *windows, size_t count)
{
    char path[64];
    uint64_t entries[8192];
    snprintf(path, sizeof(path), "/proc/%d/pagemap", pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -errno;
    for (uint64_t at = 0; at < length; ) {
        size_t pages = (length - at) / 4096;
        if (pages > 8192) pages = 8192;
        ssize_t got = pread(fd, entries, pages * 8, (address + at) / 4096 * 8);
        if (got != (ssize_t)pages * 8) { int error = got < 0 ? errno : EIO; close(fd); return -error; }
        for (size_t n = 0; n < pages; n++) {
            size_t index = (file_offset + at + n * 4096) / (2 << 20);
            if ((entries[n] >> 63) && index < count) windows[index] = 1;
        }
        at += pages * 4096;
    }
    close(fd);
    return 0;
}
