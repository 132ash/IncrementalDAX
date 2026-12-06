/* SPDX-License-Identifier: GPL-2.0-only */
/* Discovery adapter only. All cache, radix and handoff code stays in IDAX. */
#include <linux/platform_device.h>
#include <linux/ioport.h>
#include <linux/dma-mapping.h>
#include <linux/irq.h>
#include <linux/acpi.h>

static u64 idax_mmio_control, idax_mmio_aperture, idax_mmio_capacity;
static unsigned int idax_mmio_irq;

static int __init idax_mmio_setup(char *str)
{
    unsigned long long control, aperture, capacity;
    unsigned int irq;
    if (sscanf(str, "%llx,%llx,%llx,%u", &control, &aperture, &capacity, &irq) != 4)
        return 0;
    if (!IS_ALIGNED(control, SZ_128K) || !IS_ALIGNED(aperture, SZ_2M) ||
        capacity < IDAX_CAPACITY || capacity > (128ULL << 30) ||
        !is_power_of_2(capacity) || aperture > U64_MAX - capacity ||
        control > U64_MAX - IDAX_CTRL_SIZE || irq < 5 || irq > 23 ||
        (control < aperture + capacity && aperture < control + IDAX_CTRL_SIZE))
        return 0;
    idax_mmio_control = control;
    idax_mmio_aperture = aperture;
    idax_mmio_capacity = capacity;
    idax_mmio_irq = irq;
    return 1;
}
__setup("idax_mmio=", idax_mmio_setup);

static int idax_platform_probe(struct platform_device *pdev)
{
    struct device *dev = &pdev->dev;
    struct idax_device *d;
    int ret, irq;

    /* The aperture must never enter the buddy allocator, including with a
     * malformed host configuration or a larger future RAM layout. */
    if (region_intersects(idax_mmio_aperture, idax_mmio_capacity,
            IORESOURCE_SYSTEM_RAM, IORES_DESC_NONE) != REGION_DISJOINT)
        return -EBUSY;
    if (!dev->dma_mask) dev->dma_mask = &dev->coherent_dma_mask;
    ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(64));
    if (ret) return dev_err_probe(dev, ret, "DMA mask\n");
    d = devm_kzalloc(dev, sizeof(*d), GFP_KERNEL);
    if (!d) return -ENOMEM;
    d->dev = dev;
    d->control = devm_platform_ioremap_resource(pdev, 0);
    if (IS_ERR(d->control)) return PTR_ERR(d->control);
    if (readq(d->control + IDAX_REG_VERSION) != IDAX_VERSION ||
        readq(d->control + IDAX_REG_CAPACITY) != idax_mmio_capacity)
        return -ENODEV;
    d->physical = idax_mmio_aperture;
    d->capacity = idax_mmio_capacity;
    d->lazy_memmap = true;
    d->address = __va(d->physical);
    mutex_init(&d->lock);
    mutex_init(&d->native_map_lock);
    mutex_init(&d->page_map_lock);
    xa_init(&d->page_maps);
    ret = idax_native_windows_init(d);
    if (ret) return dev_err_probe(dev, ret, "window initialization\n");
    idax_native_requests_init(d);
    irq = platform_get_irq(pdev, 0);
    if (irq < 0) return dev_err_probe(dev, irq, "platform IRQ\n");
    /* Virtio devices have ACPI resources in Firecracker's DSDT. This device
     * uses the controlled command line, so explicitly translate its GSI into
     * a Linux IRQ in ACPI mode instead of assuming the two numbers match. */
    if (!acpi_disabled) {
        irq = acpi_register_gsi(dev, irq, ACPI_EDGE_SENSITIVE, ACPI_ACTIVE_HIGH);
        if (irq < 0) return dev_err_probe(dev, irq, "register GSI\n");
    }
    ret = devm_request_irq(dev, irq, idax_native_interrupt, 0, "idax-native", d);
    if (ret) return dev_err_probe(dev, ret, "request IRQ\n");
    d->native_irq = true;
    d->major = register_blkdev(0, "idax");
    if (d->major < 0) return d->major;
    d->misc = (struct miscdevice) {
        .minor = MISC_DYNAMIC_MINOR, .name = "idax-control",
        .fops = &control_fops, .mode = 0600,
    };
    ret = misc_register(&d->misc);
    if (ret) { unregister_blkdev(d->major, "idax"); return ret; }
    platform_set_drvdata(pdev, d);
    dev_info(dev, "IDAX MMIO control=%#llx aperture=%#llx size=%#llx irq=%d lazy=1\n",
        idax_mmio_control, d->physical, d->capacity, irq);
    return 0;
}

static struct platform_driver idax_platform_driver = {
    .probe = idax_platform_probe,
    .driver = { .name = "idax-mmio" },
};

static int __init idax_platform_init(void)
{
    struct platform_device *pdev;
    struct resource resources[2];
    int ret;
    if (!idax_mmio_capacity) return 0;
    resources[0] = (struct resource) {
        .start = idax_mmio_control,
        .end = idax_mmio_control + IDAX_CTRL_SIZE - 1,
        .flags = IORESOURCE_MEM,
    };
    resources[1] = (struct resource) {
        .start = idax_mmio_irq, .end = idax_mmio_irq, .flags = IORESOURCE_IRQ,
    };
    ret = platform_driver_register(&idax_platform_driver);
    if (ret) return ret;
    pdev = platform_device_register_resndata(NULL, "idax-mmio", -1,
        resources, ARRAY_SIZE(resources), NULL, 0);
    if (IS_ERR(pdev)) {
        platform_driver_unregister(&idax_platform_driver);
        return PTR_ERR(pdev);
    }
    return 0;
}
device_initcall(idax_platform_init);
