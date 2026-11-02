/* Run inside a disposable IDAX guest. Allocation cases can continue; the BIO
 * case intentionally leaves the upper in its terminal I/O-error state. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "uapi.h"

enum { PAGE = 4096, PAGES = 1024 };
static const char *fault_dir;
static const char *device_flag;
static int task_flag = -1;
static char kernel_log[1024 * 1024];

static void fail(const char *what)
{
    perror(what);
    exit(1);
}

#define CHECK(test) do { if (!(test)) fail(#test); } while (0)

static int setting(const char *path, const char *value)
{
    int fd = open(path, O_WRONLY);
    if (fd < 0) return -1;
    ssize_t n = write(fd, value, strlen(value));
    int saved = errno;
    close(fd);
    errno = saved;
    return n == (ssize_t)strlen(value) ? 0 : -1;
}

static void parameter(const char *name, const char *value)
{
    char path[512];
    snprintf(path, sizeof(path), "%s/%s", fault_dir, name);
    CHECK(!setting(path, value));
}

static void disarm(void)
{
    if (task_flag >= 0) {
        lseek(task_flag, 0, SEEK_SET);
        if (write(task_flag, "0", 1) < 0) perror("reset task fault flag");
    }
    if (fault_dir) {
        char path[512];
        snprintf(path, sizeof(path), "%s/probability", fault_dir);
        if (setting(path, "0") < 0) perror("reset fault probability");
    }
    if (device_flag && setting(device_flag, "0") < 0)
        perror("reset device fault flag");
}

static void configure(bool allocation, unsigned interval)
{
    char value[32];
    parameter("probability", "0");
    parameter("task-filter", "1");
    parameter("times", "1");
    parameter("space", "0");
    parameter("verbose", "2");
    snprintf(value, sizeof(value), "%u", interval);
    parameter("interval", value);
    if (allocation) {
        parameter("min-order", "0");
        parameter("ignore-gfp-wait", "0");
        parameter("ignore-gfp-highmem", "0");
    } else {
        CHECK(!setting(device_flag, "1"));
    }
    parameter("probability", "100");
    CHECK(lseek(task_flag, 0, SEEK_SET) == 0);
    CHECK(write(task_flag, "1", 1) == 1);
}

static struct idax_cache_stats stats(int control, unsigned view)
{
    struct idax_cache_stats result = {.id = view};
    CHECK(!ioctl(control, IDAX_CACHE_STATS, &result));
    return result;
}

static int upper_error(int control, unsigned view)
{
    struct idax_page_status status = {.id = view};
    CHECK(!ioctl(control, IDAX_PAGE_STATUS, &status));
    return status.error;
}

static bool fault_stack(int fd)
{
    size_t used = 0;
    while (used + 4096 < sizeof(kernel_log)) {
        ssize_t n = read(fd, kernel_log + used, sizeof(kernel_log) - used - 1);
        if (n < 0 && errno == EAGAIN) break;
        if (n < 0 && errno == EPIPE) continue;
        CHECK(n >= 0);
        if (!n) break;
        used += n;
    }
    kernel_log[used] = 0;
    /* Keep the stack as raw evidence and require the actual writeback path. */
    fputs(kernel_log, stderr);
    return strstr(kernel_log, "FAULT_INJECTION") && strstr(kernel_log, "flush_resident");
}

int main(int argc, char **argv)
{
    if (argc < 5 || argc > 6) {
        fprintf(stderr, "usage: %s MOUNT VIEW alloc|bio INTERVAL [DEVICE_SYSFS_FLAG]\n", argv[0]);
        return 2;
    }
    bool allocation = !strcmp(argv[3], "alloc");
    CHECK(allocation || !strcmp(argv[3], "bio"));
    unsigned view = strtoul(argv[2], NULL, 10);
    unsigned interval = strtoul(argv[4], NULL, 10);
    CHECK(interval > 0);
    fault_dir = allocation ? "/sys/kernel/debug/fail_page_alloc" :
                             "/sys/kernel/debug/fail_make_request";
    if (!allocation) {
        CHECK(argc == 6);
        device_flag = argv[5];
    }
    task_flag = open("/proc/self/make-it-fail", O_WRONLY);
    CHECK(task_flag >= 0);
    CHECK(!atexit(disarm));
    int control = open("/dev/idax-control", O_RDWR);
    CHECK(control >= 0);
    CHECK(!upper_error(control, view));
    int kmsg = open("/dev/kmsg", O_RDONLY | O_NONBLOCK);
    CHECK(kmsg >= 0);
    char path[4096];
    snprintf(path, sizeof(path), "%s/p11-writeback-fault-%ld", argv[1], (long)getpid());
    int fd = open(path, O_CREAT | O_EXCL | O_RDWR, 0600);
    CHECK(fd >= 0);
    unsigned char buffer[PAGE];
    memset(buffer, 0x31, sizeof(buffer));
    for (unsigned page = 0; page < PAGES; page++)
        CHECK(pwrite(fd, buffer, PAGE, (off_t)page * PAGE) == PAGE);
    CHECK(!fsync(fd));
    memset(buffer, 0x72, sizeof(buffer));
    for (unsigned page = 0; page < PAGES; page++)
        CHECK(pwrite(fd, buffer, PAGE, (off_t)page * PAGE) == PAGE);
    struct idax_cache_stats before = stats(control, view);
    CHECK(before.dirty_pages > 128);
    CHECK(lseek(kmsg, 0, SEEK_END) >= 0);
    configure(allocation, interval);
    errno = 0;
    int result = fsync(fd), first_errno = errno;
    disarm();
    int latched = upper_error(control, view);
    struct idax_cache_stats after = stats(control, view);
    bool in_writeback = fault_stack(kmsg);
    printf("{\"test\":\"writeback_fault\",\"mode\":\"%s\",\"interval\":%u,"
           "\"result\":%d,\"errno\":%d,\"upper_error\":%d,"
           "\"dirty_before\":%llu,\"dirty_after\":%llu,\"writeback_stack\":%s}\n",
           argv[3], interval, result, first_errno, latched,
           (unsigned long long)before.dirty_pages, (unsigned long long)after.dirty_pages,
           in_writeback ? "true" : "false");
    fflush(stdout);
    CHECK(in_writeback);
    CHECK(result == -1);
    CHECK(after.dirty_pages > 0);
    if (allocation) {
        CHECK(first_errno == ENOMEM && !latched);
        CHECK(!fsync(fd));
        CHECK(!upper_error(control, view));
        for (unsigned page = 0; page < PAGES; page++) {
            CHECK(pread(fd, buffer, PAGE, (off_t)page * PAGE) == PAGE);
            for (unsigned i = 0; i < PAGE; i++) CHECK(buffer[i] == 0x72);
        }
        CHECK(!close(fd));
        CHECK(!unlink(path));
        puts("{\"test\":\"writeback_alloc_retry\",\"verified\":true}");
    } else {
        CHECK(first_errno == EIO && latched == -EIO);
        errno = 0;
        CHECK(fsync(fd) == -1 && errno == EIO);
        CHECK(upper_error(control, view) == -EIO);
        CHECK(!close(fd));
        puts("{\"test\":\"writeback_bio_error_sticky\",\"verified\":true}");
    }
    CHECK(!close(kmsg));
    CHECK(!close(control));
    return 0;
}
