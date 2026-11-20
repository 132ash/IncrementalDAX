#include <stddef.h>
#include <stdint.h>

/* Every requested page is actually loaded. Content comparisons run separately. */
void idax_mapping_scan(const unsigned char *address, size_t pages,
                       const uint32_t *order)
{
    volatile unsigned char sink = 0;
    for (size_t n = 0; n < pages; n++)
        sink = *(const volatile unsigned char *)(address +
            (size_t)(order ? order[n] : n) * 4096);
    (void)sink;
}
