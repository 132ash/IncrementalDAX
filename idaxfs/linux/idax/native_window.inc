/* A lazy 4 KiB allocator inside the top GiB of the existing device aperture.
 * Only used spans acquire descriptors. Sources retain their original extent
 * and a separate alias coordinate until entries, PTEs and GUP references drain. */
static int window_dma(struct idax_device *d)
{
    lockdep_assert_held(&d->window_lock);
    if (!d->window_request)
        d->window_request = dma_alloc_coherent(&d->pci->dev, IDAX_MAP_BYTES,
            &d->window_request_dma, GFP_KERNEL);
    return d->window_request ? 0 : -ENOMEM;
}

static int window_request(struct native_source *s, u64 operation)
{
    struct idax_device *d = s->dev;
    __le64 *r = d->window_request;
    lockdep_assert_held(&d->window_lock);
    r[0] = cpu_to_le64(operation);
    r[1] = cpu_to_le64(s->extent.binding);
    r[2] = cpu_to_le64(s->extent.generation);
    r[3] = cpu_to_le64(s->extent.offset);
    r[4] = cpu_to_le64(s->extent.length);
    r[5] = cpu_to_le64(s->mapped_offset);
    r[6] = cpu_to_le64(s->window_token);
    r[7] = cpu_to_le64(EIO);
    dma_wmb();
    writeq(d->window_request_dma, d->control + IDAX_REG_WINDOW);
    dma_rmb();
    return -(int)le64_to_cpu(r[7]);
}

static int window_allocate(struct native_source *s)
{
    struct idax_device *d = s->dev;
    u64 offset, length = s->extent.length;
    int ret = 0;
    mutex_lock(&d->window_lock);
    if (!d->window_pool) {
        d->window_pool = gen_pool_create(PAGE_SHIFT, dev_to_node(&d->pci->dev));
        if (!d->window_pool) { ret = -ENOMEM; goto out; }
    }
    ret = window_dma(d);
    if (ret) goto out;
    offset = gen_pool_alloc(d->window_pool, length);
    if (!offset && d->window_reserved < IDAX_WINDOW_BYTES) {
        u64 more = min_t(u64, ALIGN(length, SZ_2M), IDAX_WINDOW_BYTES - d->window_reserved);
        ret = gen_pool_add(d->window_pool, d->capacity - IDAX_WINDOW_BYTES + d->window_reserved,
                           more, dev_to_node(&d->pci->dev));
        if (ret) goto out;
        d->window_reserved += more;
        offset = gen_pool_alloc(d->window_pool, length);
    }
    if (!offset) { ret = -ENOSPC; goto out; }
    if (d->window_sequence == U64_MAX) {
        gen_pool_free(d->window_pool, offset, length);
        ret = -EOVERFLOW; goto out;
    }
    s->mapped_offset = offset;
    s->window_token = ++d->window_sequence;
    ret = window_request(s, IDAX_WINDOW_MAP);
    if (ret) {
        gen_pool_free(d->window_pool, offset, length);
        s->window_token = 0;
        s->mapped_offset = s->extent.offset;
    } else {
        d->window_maps++;
        d->window_bytes += length;
    }
out:
    mutex_unlock(&d->window_lock);
    return ret;
}

static int window_release(struct native_source *s)
{
    struct idax_device *d = s->dev;
    int ret;
    mutex_lock(&d->window_lock);
    ret = window_request(s, IDAX_WINDOW_UNMAP);
    if (!ret) {
        gen_pool_free(d->window_pool, s->mapped_offset, s->extent.length);
        d->window_unmaps++;
        d->window_bytes -= s->extent.length;
        s->window_token = 0;
    }
    mutex_unlock(&d->window_lock);
    return ret;
}

static void windows_destroy(void *opaque)
{
    struct idax_device *d = opaque;
    /* Registered at probe, before the retire queue's managed teardown. */
    WARN_ON(d->window_bytes);
    if (d->window_request)
        dma_free_coherent(&d->pci->dev, IDAX_MAP_BYTES, d->window_request, d->window_request_dma);
    if (d->window_pool) gen_pool_destroy(d->window_pool);
}

int idax_native_windows_init(struct idax_device *d)
{
    mutex_init(&d->window_lock);
    return devm_add_action_or_reset(&d->pci->dev, windows_destroy, d);
}

static int source_get_pages(struct native_source *s)
{
    int ret;
    s->mapped_offset = s->extent.offset;
    if (compact_windows && !s->wide_policy &&
        !binding_dense(s->binding, s->extent.offset, s->extent.length)) {
        ret = window_allocate(s);
        if (ret && ret != -ENOSPC) return ret;
        if (ret) s->dev->window_fallbacks++;
    }
    ret = idax_get_pages(s->dev, s->mapped_offset, s->extent.length);
    if (ret) return ret; /* source_put also retires an alias without descriptors */
    s->pages_held = true;
    return 0;
}

static int native_read_prepare(struct native_binding *b, u64 offset, u64 length)
{
    struct idax_device *d = b->dev;
    u64 first = round_down(offset, PAGE_SIZE);
    u64 bytes = round_up(offset + length, PAGE_SIZE) - first;
    struct native_source request = { .dev = d, .extent = {
        .binding = b->extent.binding, .generation = b->extent.generation,
        .offset = first, .length = bytes } };
    int ret;
    mutex_lock(&d->window_lock);
    ret = window_dma(d);
    if (!ret) ret = window_request(&request, IDAX_WINDOW_PREPARE);
    mutex_unlock(&d->window_lock);
    atomic64_inc(&short_read_stats[SR_PREPARE_CALLS]);
    atomic64_add(bytes, &short_read_stats[SR_PREPARE_BYTES]);
    return ret;
}
