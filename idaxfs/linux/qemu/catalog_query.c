/* Bounded userspace traversal of the existing guest catalog ioctls. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

struct extent { uint64_t logical, offset, length, binding, generation; };
struct request { int32_t fd; uint32_t count; uint64_t extents, cursor, flags; };
struct handle { unsigned int bytes; int type; uint32_t ino, generation; };

static uint64_t ns(void)
{
    struct timespec value;
    clock_gettime(CLOCK_MONOTONIC, &value);
    return (uint64_t)value.tv_sec * 1000000000 + value.tv_nsec;
}

static uint64_t get64(const void *p)
{
    uint64_t value;
    memcpy(&value, p, sizeof(value));
    return value;
}

/* metrics: handle time, ioctl time, opens, ioctls, requested bytes, stale, scratch. */
int64_t idax_catalog_query(int root, int control, const void *input,
        uint64_t input_bytes, void *output, uint64_t capacity, uint64_t *metrics)
{
    const unsigned char *data = input;
    unsigned char *out = output;
    uint32_t mode, count, buffer_count = 64;
    struct extent *buffer;
    uint64_t used = 0;
    int error = 0;
    if (input_bytes < 16 || capacity > (2U << 20) || memcmp(data, "IDAXIDS1", 8))
        return -EINVAL;
    memcpy(&mode, data + 8, 4);
    memcpy(&count, data + 12, 4);
    if ((mode != 1 && mode != 2) || !count || count > 1024 || input_bytes != 16 + (uint64_t)count * 24)
        return -EINVAL;
    for (unsigned int n = 0; n < count; n++) {
        const unsigned char *row = data + 16 + n * 24;
        if (get64(row) > UINT32_MAX || get64(row + 8) > UINT32_MAX || get64(row + 16) >= (1ULL << 63))
            return -EINVAL;
    }
    buffer = malloc(buffer_count * sizeof(*buffer));
    if (!buffer) return -ENOMEM;
    memset(metrics, 0, 7 * sizeof(*metrics));
    metrics[6] = buffer_count * sizeof(*buffer);
    for (unsigned int n = 0; n < count && !error; n++) {
        const unsigned char *row = data + 16 + n * 24;
        uint64_t ino = get64(row), generation = get64(row + 8), size = get64(row + 16);
        uint64_t begin = used, ranges = 0, cursor = 0, limit = size & ~4095ULL;
        struct handle h = {8, 1, ino, generation};
        unsigned int requested = 64;
        uint64_t tick;
        int fd;
        if (mode == 1 && !limit) continue;
        tick = ns();
        fd = open_by_handle_at(root, (struct file_handle *)&h, O_RDONLY | O_CLOEXEC);
        metrics[0] += ns() - tick;
        if (fd < 0) {
            if (errno == ESTALE) { metrics[5]++; continue; }
            error = errno; break;
        }
        metrics[2]++;
        if (mode == 1) {
            if (capacity - used < 32) { close(fd); error = ENOSPC; break; }
            used += 32;
        }
        for (;;) {
            struct request req;
            unsigned int kept;
            int finished = 0;
            if (requested > buffer_count) {
                void *fresh = realloc(buffer, requested * sizeof(*buffer));
                if (!fresh) { error = ENOMEM; break; }
                buffer = fresh; buffer_count = requested;
                metrics[6] = buffer_count * sizeof(*buffer);
            }
            req = (struct request){fd, requested, (uintptr_t)buffer, cursor, mode};
            tick = ns();
            if (ioctl(control, 0xc020492eUL, &req)) { error = errno; break; }
            metrics[1] += ns() - tick; metrics[3]++;
            metrics[4] += requested * sizeof(*buffer);
            if (req.count > requested) { error = EPROTO; break; }
            kept = req.count;
            if (mode == 1) {
                while (kept && buffer[kept-1].logical >= limit) { kept--; finished = 1; }
                if (kept && buffer[kept-1].length >= limit - buffer[kept-1].logical) {
                    buffer[kept-1].length = limit - buffer[kept-1].logical;
                    finished = 1;
                }
            }
            if ((uint64_t)kept * sizeof(*buffer) > capacity - used) { error = ENOSPC; break; }
            memcpy(out + used, buffer, kept * sizeof(*buffer));
            used += kept * sizeof(*buffer); ranges += kept;
            if (finished || req.count < requested) break;
            if (req.cursor <= cursor) { error = EPROTO; break; }
            cursor = req.cursor;
            if (requested < 8192) requested = requested < 2048 ? requested * 4 : 8192;
        }
        close(fd);
        if (mode == 1) {
            if (ranges) {
                uint64_t header[] = {ino, generation, size, ranges};
                memcpy(out + begin, header, sizeof(header));
            } else used = begin;
        }
    }
    free(buffer);
    return error ? -(int64_t)error : (int64_t)used;
}
