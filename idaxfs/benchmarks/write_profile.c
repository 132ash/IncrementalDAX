/* Optional per-thread kernel CPU-clock sampling for checkpoint write analysis. */
#define _GNU_SOURCE
#include <errno.h>
#include <linux/perf_event.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

static int event_fd = -1;
/* Counting tracepoints per application thread keeps background allocation
 * and writeback out of independent mechanism measurements. */
int write_count_open(uint64_t config)
{
    struct perf_event_attr attr = {
        .size = sizeof(attr), .type = PERF_TYPE_TRACEPOINT,
        .config = config, .disabled = 1,
    };
    int fd = syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
    return fd < 0 ? -errno : fd;
}
static struct perf_event_mmap_page *metadata;
enum { RING_PAGES = 2048 };

int write_profile_start(void)
{
    struct perf_event_attr attr = {
        .size = sizeof(attr), .type = PERF_TYPE_SOFTWARE,
        .config = PERF_COUNT_SW_CPU_CLOCK, .disabled = 1,
        .sample_type = PERF_SAMPLE_IP | PERF_SAMPLE_CALLCHAIN,
        .freq = 1, .sample_freq = 997,
        .exclude_user = 1, .exclude_callchain_user = 1,
    };
    event_fd = syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
    if (event_fd < 0) return -errno;
    metadata = mmap(NULL, (RING_PAGES + 1UL) * 4096,
                    PROT_READ | PROT_WRITE, MAP_SHARED, event_fd, 0);
    if (metadata == MAP_FAILED) {
        int error = errno;
        close(event_fd); event_fd = -1;
        return -error;
    }
    if (ioctl(event_fd, PERF_EVENT_IOC_ENABLE, 0)) return -errno;
    return 0;
}

static void ring_copy(void *dst, uint64_t position, size_t length)
{
    const char *ring = (char *)metadata + metadata->data_offset;
    size_t size = metadata->data_size, offset = position & (size - 1);
    size_t first = size - offset;
    if (first > length) first = length;
    memcpy(dst, ring + offset, first);
    memcpy((char *)dst + first, ring, length - first);
}

int write_profile_stop(const char *path)
{
    if (ioctl(event_fd, PERF_EVENT_IOC_DISABLE, 0)) return -errno;
    uint64_t head = __atomic_load_n(&metadata->data_head, __ATOMIC_ACQUIRE);
    uint64_t tail = metadata->data_tail, samples = 0, lost = 0;
    int overflow = head - tail > metadata->data_size;
    FILE *output = fopen(path, "w");
    if (!output) return -errno;
    fprintf(output, "{\"test\":\"profile_stacks\",\"stacks\":[");
    while (!overflow && tail < head) {
        struct perf_event_header header;
        ring_copy(&header, tail, sizeof(header));
        if (header.size < sizeof(header) || tail + header.size > head) {
            overflow = 1;
            break;
        }
        if (header.type == PERF_RECORD_SAMPLE) {
            uint64_t data[130];
            size_t length = header.size - sizeof(header);
            if (length > sizeof(data)) length = sizeof(data);
            ring_copy(data, tail + sizeof(header), length);
            if (length < 16) { overflow = 1; break; }
            fprintf(output, "%s{\"count\":1,\"ips\":[\"%llx\"", samples ? "," : "",
                    (unsigned long long)data[0]);
            for (unsigned i = 0; i < data[1] && 16 + 8 * i < length; i++)
                if (data[2+i] < (uint64_t)PERF_CONTEXT_MAX && data[2+i] != data[0])
                    fprintf(output, ",\"%llx\"", (unsigned long long)data[2+i]);
            fprintf(output, "]}");
            samples++;
        } else if (header.type == PERF_RECORD_LOST) {
            uint64_t data[2];
            ring_copy(data, tail + sizeof(header), sizeof(data));
            lost += data[1];
        }
        tail += header.size;
    }
    fprintf(output, "],\"samples\":%llu,\"lost\":%llu,\"overflow\":%d}\n",
            (unsigned long long)samples, (unsigned long long)lost, overflow);
    int error = fclose(output) ? errno : 0;
    munmap(metadata, (RING_PAGES + 1UL) * 4096);
    close(event_fd); event_fd = -1;
    return -error;
}
