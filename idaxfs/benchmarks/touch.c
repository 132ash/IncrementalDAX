#include <stddef.h>
#include <stdint.h>
/* No allocation/copy: access one byte of each already existing mmap page. */
uint64_t touch_pages(const volatile unsigned char *address, size_t length)
{
    uint64_t sum = 0;
    for (size_t offset = 0; offset < length; offset += 4096)
        sum += address[offset];
    return sum;
}
