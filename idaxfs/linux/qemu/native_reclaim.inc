/* The guest retains the removed pages until this synchronous DMA completes.
 * Use the balloon discard primitive: anonymous RAM uses DONTNEED, file RAM
 * follows the existing punch-hole/private mapping semantics. */
static void reclaim_command(IDaxState *s, uint64_t dma)
{
    uint64_t header[4], *rows, pages = 0, started;
    unsigned int count;
    int error = EINVAL;
    if ((dma & 7) || pci_dma_read(&s->parent, dma, header, sizeof(header))) return;
    count = le64_to_cpu(header[0]);
    if (!count || count > IDAX_RECLAIM_RANGES) goto reply;
    if (ram_block_discard_is_disabled() || migration_in_incoming_postcopy()) {
        error = EBUSY; goto reply;
    }
    rows = g_new(uint64_t, count * 2);
    if (pci_dma_read(&s->parent, dma + sizeof(header), rows, count * 16)) {
        g_free(rows); goto reply;
    }
    started = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    error = 0;
    for (unsigned int n = 0; n < count; n++) {
        hwaddr gpa = le64_to_cpu(rows[n*2]);
        uint64_t bytes = le64_to_cpu(rows[n*2+1]);
        if (!bytes || ((gpa | bytes) & 4095) || gpa > UINT64_MAX - bytes) {
            error = EINVAL; break;
        }
        while (bytes) {
            MemoryRegionSection section = memory_region_find(get_system_memory(), gpa, bytes);
            uint64_t part = int128_get64(section.size);
            ram_addr_t offset;
            RAMBlock *rb;
            if (!section.mr || !part || !memory_region_is_ram(section.mr) ||
                memory_region_is_rom(section.mr) || memory_region_is_romd(section.mr)) {
                if (section.mr) memory_region_unref(section.mr);
                error = EINVAL; break;
            }
            rb = qemu_ram_block_from_host(memory_region_get_ram_ptr(section.mr) +
                                          section.offset_within_region, false, &offset);
            if (!rb || !QEMU_IS_ALIGNED(offset | part, qemu_ram_pagesize(rb)) ||
                part > qemu_ram_get_used_length(rb) - offset) error = EINVAL;
            else {
                int ret = ram_block_discard_range(rb, offset, part);
                if (ret) error = -ret;
                else pages += part >> 12;
            }
            memory_region_unref(section.mr);
            if (error) break;
            bytes -= part; gpa += part;
        }
        if (error) break;
    }
    header[3] = cpu_to_le64(qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - started);
    g_free(rows);
reply:
    header[1] = cpu_to_le64(error);
    header[2] = cpu_to_le64(pages);
    pci_dma_write(&s->parent, dma, header, sizeof(header));
}
