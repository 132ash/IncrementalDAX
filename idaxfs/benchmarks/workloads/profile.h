/* Diagnostic builds only: counters and kernel CPU-clock stacks are enabled
 * after workers warm up and disabled before verification and final fsync. */
#ifndef P11_PROFILE_H
#define P11_PROFILE_H
#include <dirent.h>
#include <linux/perf_event.h>
#include <sys/mman.h>
#include <sys/syscall.h>

enum { P11_EVENTS = 6, P11_TASKS = 64, P11_RING_PAGES = 2048,
       P11_STACK_SLOTS = 32768, P11_DEPTH = 24 };
struct p11_event { int fd, error; void *ring; };
struct p11_stack { uint64_t hash, count, ip[P11_DEPTH]; unsigned depth; };
static struct p11_event p11_events[P11_TASKS][P11_EVENTS];
static struct p11_stack *p11_stacks;
static unsigned p11_tasks, p11_threads, p11_bytes;
static const char *p11_test;
static const char *p11_names[] = {"cycles", "instructions", "branches",
                                "branch_misses", "cache_misses", "cpu_clock"};
static const uint64_t p11_configs[] = {PERF_COUNT_HW_CPU_CYCLES,
    PERF_COUNT_HW_INSTRUCTIONS, PERF_COUNT_HW_BRANCH_INSTRUCTIONS,
    PERF_COUNT_HW_BRANCH_MISSES, PERF_COUNT_HW_CACHE_MISSES, PERF_COUNT_SW_CPU_CLOCK};

static void p11_profile_start(const char *test, unsigned threads, unsigned bytes)
{
    DIR *directory = opendir("/proc/self/task");
    struct dirent *entry;
    assert(directory);
    p11_tasks = 0; p11_test = test; p11_threads = threads; p11_bytes = bytes;
    p11_stacks = calloc(P11_STACK_SLOTS, sizeof(*p11_stacks));
    assert(p11_stacks);
    while ((entry = readdir(directory))) {
        char *end;
        long tid = strtol(entry->d_name, &end, 10);
        if (*end || tid <= 0 || tid == syscall(SYS_gettid)) continue;
        assert(p11_tasks < P11_TASKS);
        for (unsigned i = 0; i < P11_EVENTS; i++) {
            struct perf_event_attr attr = {.size=sizeof(attr), .disabled=1,
                .type=i == 5 ? PERF_TYPE_SOFTWARE : PERF_TYPE_HARDWARE,
                .config=i == 4 ? PERF_COUNT_HW_CACHE_MISSES : p11_configs[i],
                .read_format=PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING};
            struct p11_event *event = &p11_events[p11_tasks][i];
            *event = (struct p11_event){.fd=-1};
            if (i == 5) {
                attr.sample_type = PERF_SAMPLE_IP | PERF_SAMPLE_CALLCHAIN;
                attr.freq = 1; attr.sample_freq = 997;
                attr.exclude_user = 1; attr.exclude_callchain_user = 1;
            }
            event->fd = syscall(SYS_perf_event_open, &attr, tid, -1, -1, 0);
            if (event->fd < 0) { event->error = errno; continue; }
            if (i == 5) {
                size_t size = (P11_RING_PAGES + 1UL) * 4096;
                event->ring = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, event->fd, 0);
                if (event->ring == MAP_FAILED) {
                    event->error = errno; event->ring = NULL;
                    close(event->fd); event->fd = -1;
                }
            }
        }
        p11_tasks++;
    }
    closedir(directory);
    for (unsigned t=0; t<p11_tasks; t++) for (unsigned i=0; i<P11_EVENTS; i++)
        if (p11_events[t][i].fd >= 0)
            assert(!ioctl(p11_events[t][i].fd, PERF_EVENT_IOC_ENABLE, 0));
}

static void p11_ring_copy(void *destination, const char *ring, size_t size,
                          uint64_t position, size_t length)
{
    size_t offset = position & (size - 1), first = size - offset;
    if (first > length) first = length;
    memcpy(destination, ring + offset, first);
    memcpy((char *)destination + first, ring, length - first);
}

static int p11_stack_compare(const void *a, const void *b)
{
    uint64_t x = ((const struct p11_stack *)a)->count;
    uint64_t y = ((const struct p11_stack *)b)->count;
    return (x < y) - (x > y);
}

static void p11_profile_stop(void)
{
    uint64_t samples=0, lost=0, overflow=0;
    for (unsigned t=0; t<p11_tasks; t++) for (unsigned i=0; i<P11_EVENTS; i++)
        if (p11_events[t][i].fd >= 0)
            assert(!ioctl(p11_events[t][i].fd, PERF_EVENT_IOC_DISABLE, 0));
    for (unsigned i=0; i<P11_EVENTS; i++) {
        uint64_t value=0, enabled=0, running=0;
        unsigned available=0; int error=0;
        for (unsigned t=0; t<p11_tasks; t++) {
            struct p11_event *event=&p11_events[t][i];
            uint64_t count[3];
            if (event->fd < 0) { error=event->error; continue; }
            assert(read(event->fd, count, sizeof(count)) == sizeof(count));
            value += count[0]; enabled += count[1]; running += count[2]; available++;
        }
        printf("{\"test\":\"profile_counter\",\"workload\":\"%s\",\"threads\":%u,\"io_bytes\":%u,\"event\":\"%s\",\"value\":%llu,\"enabled_ns\":%llu,\"running_ns\":%llu,\"available_tasks\":%u,\"tasks\":%u,\"errno\":%d}\n",
               p11_test,p11_threads,p11_bytes,p11_names[i],(unsigned long long)value,
               (unsigned long long)enabled,(unsigned long long)running,available,p11_tasks,error);
    }
    for (unsigned t=0; t<p11_tasks; t++) {
        struct perf_event_mmap_page *meta=p11_events[t][5].ring;
        if (!meta) continue;
        uint64_t head=__atomic_load_n(&meta->data_head,__ATOMIC_ACQUIRE), tail=meta->data_tail;
        size_t size=meta->data_size;
        const char *ring=(char *)meta+meta->data_offset;
        if (head-tail>size) { overflow++; continue; }
        while (tail<head) {
            struct perf_event_header header;
            p11_ring_copy(&header,ring,size,tail,sizeof(header));
            assert(header.size>=sizeof(header) && tail+header.size<=head);
            if (header.type==PERF_RECORD_SAMPLE) {
                uint64_t data[2+128], ip[P11_DEPTH], hash=UINT64_C(1469598103934665603);
                unsigned depth=0;
                size_t length=header.size-sizeof(header);
                if (length>sizeof(data)) length=sizeof(data);
                p11_ring_copy(data,ring,size,tail+sizeof(header),length);
                assert(length>=16);
                ip[depth++]=data[0];
                for (unsigned j=0; j<data[1] && 16+8*j<length && depth<P11_DEPTH; j++)
                    if (data[2+j] < (uint64_t)PERF_CONTEXT_MAX && data[2+j]!=data[0])
                        ip[depth++]=data[2+j];
                for (unsigned j=0; j<depth; j++) { hash^=ip[j]; hash*=UINT64_C(1099511628211); }
                if (!hash) hash=1;
                unsigned slot=hash&(P11_STACK_SLOTS-1), attempts=0;
                while (p11_stacks[slot].hash && (p11_stacks[slot].hash!=hash ||
                       p11_stacks[slot].depth!=depth || memcmp(p11_stacks[slot].ip,ip,depth*8))) {
                    slot=(slot+1)&(P11_STACK_SLOTS-1);
                    if (++attempts==P11_STACK_SLOTS) break;
                }
                if (attempts==P11_STACK_SLOTS) overflow++;
                else {
                    p11_stacks[slot].hash=hash; p11_stacks[slot].depth=depth;
                    memcpy(p11_stacks[slot].ip,ip,depth*8); p11_stacks[slot].count++;
                }
                samples++;
            } else if (header.type==PERF_RECORD_LOST) {
                uint64_t data[2]; p11_ring_copy(data,ring,size,tail+sizeof(header),sizeof(data));
                lost+=data[1];
            }
            tail+=header.size;
        }
    }
    qsort(p11_stacks,P11_STACK_SLOTS,sizeof(*p11_stacks),p11_stack_compare);
    printf("{\"test\":\"profile_stacks\",\"workload\":\"%s\",\"threads\":%u,\"io_bytes\":%u,\"samples\":%llu,\"lost\":%llu,\"overflow\":%llu,\"stacks\":[",
           p11_test,p11_threads,p11_bytes,(unsigned long long)samples,(unsigned long long)lost,(unsigned long long)overflow);
    for (unsigned s=0; s<P11_STACK_SLOTS && p11_stacks[s].count; s++) {
        printf("%s{\"count\":%llu,\"ips\":[",s ? "," : "",(unsigned long long)p11_stacks[s].count);
        for (unsigned j=0; j<p11_stacks[s].depth; j++)
            printf("%s\"%llx\"",j ? "," : "",(unsigned long long)p11_stacks[s].ip[j]);
        printf("]}");
    }
    printf("]}\n"); fflush(stdout);
    for (unsigned t=0; t<p11_tasks; t++) for (unsigned i=0; i<P11_EVENTS; i++) {
        if (p11_events[t][i].ring) munmap(p11_events[t][i].ring,(P11_RING_PAGES+1UL)*4096);
        if (p11_events[t][i].fd>=0) close(p11_events[t][i].fd);
    }
    free(p11_stacks);
}
#endif
