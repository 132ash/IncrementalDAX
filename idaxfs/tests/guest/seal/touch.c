/* Count faults inside the page walk, excluding the Python test controller. */
#include <stdint.h>
#include <stddef.h>
#include <sys/resource.h>

struct seal_touch_result { uint64_t sum, minor, major; };

void seal_touch(const volatile unsigned char *bytes, size_t length,
                struct seal_touch_result *result)
{
    struct rusage before = {0}, after = {0};
    uint64_t sum = 0;
    getrusage(RUSAGE_SELF, &after); /* prefault both output buffers */
    getrusage(RUSAGE_SELF, &before);
    for (size_t offset = 0; offset < length; offset += 4096)
        sum += bytes[offset];
    getrusage(RUSAGE_SELF, &after);
    result->sum = sum;
    result->minor = after.ru_minflt - before.ru_minflt;
    result->major = after.ru_majflt - before.ru_majflt;
}
