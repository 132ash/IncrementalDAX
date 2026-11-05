#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* Four persistent fd/VMA pairs, deterministic active-time pacing. Each file
 * has an independent writer and an 8 MiB hot range. No sync in the trajectory. */
#define FILES 4
#define PAGE 4096
#define HOT_PAGES 2048
struct file_state {
    int fd, number, error;
    size_t length;
    unsigned char *mapping;
    uint64_t versions[HOT_PAGES], random, sequence, bytes, reads, checksum;
    uint64_t start, end, wall;
    int burst;
};
struct trace { struct file_state f[FILES]; uint64_t active; };
static uint64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
static void sleep_until(uint64_t ns)
{
    struct timespec t = { ns / 1000000000, ns % 1000000000 };
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &t, NULL) == EINTR) {}
}
static void fill(uint64_t *buffer, int file, uint64_t page, uint64_t version)
{
    uint64_t value = (0xA5ULL << 56) | ((uint64_t)file << 48) | (page << 24) | version;
    for (int i = 0; i < PAGE / 8; i++) buffer[i] = value;
}
static void *writer(void *arg)
{
    struct file_state *f = arg;
    uint64_t buffer[PAGE / 8], readback[PAGE / 8];
    cpu_set_t cpus;
    CPU_ZERO(&cpus); CPU_SET(f->number, &cpus);
    f->error = pthread_setaffinity_np(pthread_self(), sizeof(cpus), &cpus);
    if (f->error) return NULL;
    /* 32 MiB/s total pwrite, or 64 MiB/s for 2 s in each 10 s mmap cycle. */
    uint64_t step = f->burst ? 244140 : 488281;
    uint64_t tick = (f->start + step - 1) / step * step;
    for (; tick < f->end; tick += step) {
        sleep_until(f->wall + tick - f->start);
        if (!f->burst || tick % 10000000000ULL < 2000000000ULL) {
            f->random = f->random * 6364136223846793005ULL + 1;
            uint64_t page = (f->random >> 32) % HOT_PAGES;
            uint64_t version = ++f->sequence;
            if (version >= (1U << 24)) { f->error = EOVERFLOW; break; }
            fill(buffer, f->number, page, version);
            if (f->burst)
                memcpy(f->mapping + page * PAGE, buffer, PAGE);
            else if (pwrite(f->fd, buffer, PAGE, page * PAGE) != PAGE) {
                f->error = errno ? errno : EIO;
                break;
            }
            f->versions[page] = version;
            f->bytes += PAGE;
        }
        // Fixed reads and computation also continue during the quiet phase.
        if ((tick / step) % 32 == 0) {
            uint64_t page = ((tick / step) * 17) % (f->length / PAGE);
            if (pread(f->fd, readback, PAGE, page * PAGE) != PAGE) {
                f->error = errno ? errno : EIO;
                break;
            }
            for (int i = 0; i < PAGE / 8; i++)
                f->checksum = (f->checksum << 1) ^ readback[i];
            f->reads += PAGE;
        }
    }
    return NULL;
}
void trace_close(struct trace *t)
{
    if (!t) return;
    for (int i = 0; i < FILES; i++) {
        if (t->f[i].mapping && t->f[i].mapping != MAP_FAILED)
            munmap(t->f[i].mapping, t->f[i].length);
        if (t->f[i].fd >= 0) close(t->f[i].fd);
    }
    free(t);
}
struct trace *trace_open(const char *root)
{
    struct trace *t = calloc(1, sizeof(*t));
    if (!t) return NULL;
    for (int i = 0; i < FILES; i++) t->f[i].fd = -1;
    for (int i = 0; i < FILES; i++) {
        struct file_state *f = &t->f[i];
        char path[4096]; struct stat st;
        snprintf(path, sizeof(path), "%s/p08-data-%d", root, i);
        f->number = i; f->random = 17 + i;
        f->fd = open(path, O_RDWR);
        if (f->fd < 0 || fstat(f->fd, &st) || st.st_size < (64 << 20)) goto fail;
        f->length = st.st_size;
        f->mapping = mmap(NULL, f->length, PROT_READ | PROT_WRITE, MAP_SHARED, f->fd, 0);
        if (f->mapping == MAP_FAILED) goto fail;
    }
    return t;
fail:
    trace_close(t);
    return NULL;
}
int trace_run(struct trace *t, double seconds, int burst)
{
    pthread_t threads[FILES];
    uint64_t wall = now_ns(), end = t->active + (uint64_t)(seconds * 1e9);
    int created = 0, error = 0;
    for (int i = 0; i < FILES; i++) {
        t->f[i].start = t->active; t->f[i].end = end;
        t->f[i].wall = wall; t->f[i].burst = burst;
        error = pthread_create(&threads[i], NULL, writer, &t->f[i]);
        if (error) break;
        created++;
    }
    for (int i = 0; i < created; i++) {
        pthread_join(threads[i], NULL);
        if (t->f[i].error) error = t->f[i].error;
    }
    t->active = end;
    return error;
}
uint64_t trace_touch(struct trace *t, int hot)
{
    uint64_t checksum = 0;
    for (int i = 0; i < FILES; i++)
        for (size_t off = 0; off < (hot ? HOT_PAGES * PAGE : t->f[i].length); off += PAGE)
            checksum += *(volatile unsigned char *)(t->f[i].mapping + off);
    return checksum;
}
int trace_verify(struct trace *t)
{
    uint64_t buffer[PAGE / 8], expected[PAGE / 8];
    for (int i = 0; i < FILES; i++)
        for (int page = 0; page < HOT_PAGES; page++) {
            fill(expected, i, page, t->f[i].versions[page]);
            if (pread(t->f[i].fd, buffer, PAGE, page * PAGE) != PAGE ||
                memcmp(buffer, expected, PAGE) ||
                memcmp(t->f[i].mapping + page * PAGE, expected, PAGE)) return EIO;
        }
    return 0;
}
uint64_t trace_bytes(struct trace *t)
{
    uint64_t bytes = 0;
    for (int i = 0; i < FILES; i++) bytes += t->f[i].bytes;
    return bytes;
}

/* Read-only mapping descriptors for pagemap observations between epochs. */
unsigned trace_mapping_count(const struct trace *t)
{
    return t ? FILES : 0;
}

uintptr_t trace_mapping_address(const struct trace *t, int index)
{
    if (!t || index < 0 || index >= FILES) return 0;
    return (uintptr_t)t->f[index].mapping;
}

size_t trace_mapping_length(const struct trace *t, int index)
{
    if (!t || index < 0 || index >= FILES) return 0;
    return t->f[index].length;
}
