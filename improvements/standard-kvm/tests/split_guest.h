// Diagnostic only. Bound the two host KVM trace windows without reading any input pages.
#include <cpuid.h>
#include <sys/klog.h>

static void marker(unsigned i)
{
    unsigned a, b, c, d;
    __cpuid_count(0x4f494400U + i, 0, a, b, c, d);
}

/* Read only after the operation. Record just relative timestamps for named
 * boot milestones and a local symbol relocation for private trace decoding. */
static void milestones(void)
{
    static const char *keys[] = {
        "Linux version ", "Memory: ", "Calibrating delay loop", "Freeing SMP",
        "smp: Bringing up secondary CPUs", "smp: Brought up", "devtmpfs: initialized",
        "NET: Registered PF_PROTOCOL", "PCI: Using", "Unpacking initramfs",
        "Initialise system trusted keyrings", "Serial: 8250", "printk: console",
        "virtio_blk virtio", "i8042:", "input: AT", "EXT4-fs (vda)", "EXT4-fs (vdb)",
        "Freeing unused kernel", "Run /init", "Run /sbin/init", "Write protecting",
        "clocksource: Switched", "checking if image is initramfs"
    };
    static const char *labels[] = {
        "linux","mem","delay","smp_free","smp_start","smp_done","devtmpfs",
        "net","pci","unpack","keys","serial","console","blk","i8042","atkbd",
        "vda","vdb","free","init","sbin","protect","clock","initramfs"
    };
    _Static_assert(sizeof(keys) == sizeof(labels), "landmark names");
    FILE *s = fopen("/proc/kallsyms","r");
    unsigned long text = 0;
    char row[512];
    while (s && fgets(row, sizeof(row), s)) {
        if (strstr(row, " T _stext\n")) { text = strtoul(row, NULL, 16); break; }
    }
    if (s) fclose(s);
    printf("\"slide\":%lu,\"milestones\":{", text ? text - 0xffffffff81000000UL : 0);
    int cap = klogctl(10, NULL, 0), emitted = 0;
    if (cap > 0 && cap <= 16*1024*1024) {
        char *log = calloc(1, (size_t)cap+1);
        int n = log ? klogctl(3, log, cap) : -1;
        if (n > 0) {
            unsigned long seen = 0;
            for (char *p = strtok(log,"\n"); p; p = strtok(NULL,"\n")) {
                unsigned long sec, us;
                if (sscanf(p,"<%*d>[%lu.%lu]", &sec, &us) != 2) continue;
                for (size_t j=0; j<sizeof(keys)/sizeof(*keys); j++) {
                    if (!(seen & (1UL<<j)) && strstr(p,keys[j])) {
                        printf("%s\"%s\":%lu",emitted++?",":"",labels[j],sec*1000000+us);
                        seen |= 1UL<<j;
                    }
                }
            }
        }
        free(log);
    }
    printf("},");
}
