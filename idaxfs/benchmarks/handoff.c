/* Versioned host frame -> two bulk ioctls; no per-page Python objects. */
#include <errno.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <sys/ioctl.h>
#include "uapi.h"

_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "handoff ABI is little endian");
_Static_assert(sizeof(struct idax_extent) == 40 && sizeof(struct idax_change) == 16,
               "handoff ABI layout");

static double now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000.0 + t.tv_nsec / 1000000.0;
}

int idax_handoff(int control, uint32_t view, int fresh, uint64_t generation,
                 const void *buffer, size_t size, double *timings)
{
    uint64_t h[6], end = 0;
    const unsigned char *bytes = buffer;
    struct idax_checkpoint request = { .id = view, .fd = fresh, .generation = generation };
    size_t changes_size, extents_size, pages = 0;
    struct idax_extent *expanded;
    int ret = 0;
    if (size < sizeof(h)) return -EINVAL;
    memcpy(h, bytes, sizeof(h));
    if (h[0] != UINT64_C(0x31464f4841584449) || h[1] != generation ||
        !h[2] || h[2] > (UINT64_C(4) << 30) || h[2] % 4096 ||
        h[4] > IDAX_MAX_EXTENTS || h[5] > IDAX_MAX_EXTENTS) return -EINVAL;
    changes_size = h[4] * sizeof(struct idax_change);
    extents_size = h[5] * sizeof(struct idax_extent);
    if (sizeof(h) + changes_size + extents_size != size) return -EINVAL;
    for (uint64_t i = 0; i < h[4]; i++) {
        struct idax_change c;
        memcpy(&c, bytes + sizeof(h) + i * sizeof(c), sizeof(c));
        if (c.logical < end || c.logical % 4096 || c.logical >= h[2] ||
            (c.offset != UINT64_MAX && c.offset % 4096)) return -EINVAL;
        end = c.logical + 4096;
    }
    end = 0;
    for (uint64_t i = 0; i < h[5]; i++) {
        struct idax_extent e;
        memcpy(&e, bytes + sizeof(h) + changes_size + i * sizeof(e), sizeof(e));
        if (e.logical < end || !e.length || e.logical >= h[2] || e.length > h[2] - e.logical ||
            (e.logical | e.offset | e.length) % 4096 || e.offset > (UINT64_C(4) << 30) ||
            e.length > (UINT64_C(4) << 30) - e.offset || e.binding >= 1024 || !e.generation)
            return -EINVAL;
        end = e.logical + e.length;
        for (uint64_t off = 0; off < e.length; off += 4096) {
            struct idax_change c;
            if (pages >= h[4]) return -EINVAL;
            memcpy(&c, bytes + sizeof(h) + pages * sizeof(c), sizeof(c));
            if (c.logical != e.logical + off) return -EINVAL;
            pages++;
        }
    }
    if (pages != h[4]) return -EINVAL;
    expanded = malloc((pages ? pages : 1) * sizeof(*expanded));
    if (!expanded) return -ENOMEM;
    pages = 0;
    for (uint64_t i = 0; i < h[5]; i++) {
        struct idax_extent e;
        memcpy(&e, bytes + sizeof(h) + changes_size + i * sizeof(e), sizeof(e));
        uint64_t length = e.length;
        e.length = 4096;
        for (uint64_t off = 0; off < length; off += 4096) {
            expanded[pages++] = e;
            e.logical += 4096;
            e.offset += 4096;
        }
    }
    request.entries = (uintptr_t)(bytes + sizeof(h));
    request.count = h[4];
    double start = now_ms();
    if (ioctl(control, IDAX_RECEIPTS, &request)) { ret = -errno; goto out; }
    timings[0] = now_ms() - start;
    request.entries = (uintptr_t)expanded;
    request.count = pages;
    request.sealed_layer = h[3];
    start = now_ms();
    if (ioctl(control, IDAX_INSTALL, &request)) { ret = -errno; goto out; }
    timings[1] = now_ms() - start;
out:
    free(expanded);
    return ret;
}
