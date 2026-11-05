/* Simulate MREMAP_FIXED failing after it removed its destination mapping. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

void *mremap(void *old_address, size_t old_size, size_t new_size, int flags, ...)
{
    void *new_address = NULL;
    void *(*original)(void *, size_t, size_t, int, ...) = dlsym(RTLD_NEXT, "mremap");
    if (flags & MREMAP_FIXED) {
        va_list args;
        va_start(args, flags);
        new_address = va_arg(args, void *);
        va_end(args);
        const char *marker = getenv("IDAX_ACTIVATION_FAULT_MARKER");
        if (marker && !unlink(marker)) {
            const char *report = getenv("IDAX_ACTIVATION_FAULT_REPORT");
            int removed = munmap(new_address, new_size);
            int fd = report ? open(report, O_WRONLY | O_CREAT | O_TRUNC, 0600) : -1;
            if (fd < 0 || removed ||
                dprintf(fd, "{\"target\":%llu,\"length\":%zu,\"errno\":%d}\n",
                        (unsigned long long)(uintptr_t)new_address, new_size, ENOMEM) < 0)
                _exit(97);
            close(fd);
            errno = ENOMEM;
            return MAP_FAILED;
        }
    }
    if (!original) {
        errno = ENOSYS;
        return MAP_FAILED;
    }
    return flags & MREMAP_FIXED ? original(old_address, old_size, new_size, flags, new_address) :
                                  original(old_address, old_size, new_size, flags);
}
