/* Frozen handoff owns every removed folio until the final TLB barrier and
 * synchronous host discard. Never report a page after returning it to buddy. */
#define RECLAIM_HELD_PAGES (256 * 1024)
static bool direct_pfn = true;
module_param(direct_pfn, bool, 0444);
static atomic64_t reclaim_tlb_flushes, reclaim_pages, reclaim_host_ns, reclaim_batches;
static atomic64_t reclaim_skipped, reclaim_errors;
struct native_reclaim {
    struct idax_device *dev;
    struct page **held;
    __le64 *wire;
    dma_addr_t dma;
    unsigned int count, capacity;
    bool flush;
};

static int reclaim_compare(const void *left, const void *right)
{
    unsigned long a = page_to_pfn(*(struct page * const *)left);
    unsigned long b = page_to_pfn(*(struct page * const *)right);
    return (a > b) - (a < b);
}

static void reclaim_notify(struct native_reclaim *r, unsigned int ranges)
{
    if (!ranges) return;
    r->wire[0] = cpu_to_le64(ranges);
    r->wire[1] = cpu_to_le64(EIO);
    r->wire[2] = r->wire[3] = 0;
    dma_wmb();
    writeq(r->dma, r->dev->control + IDAX_REG_RECLAIM);
    dma_rmb();
    atomic64_inc(&reclaim_batches);
    atomic64_add(le64_to_cpu(r->wire[2]), &reclaim_pages);
    atomic64_add(le64_to_cpu(r->wire[3]), &reclaim_host_ns);
    if (r->wire[1]) atomic64_inc(&reclaim_errors);
}

static void reclaim_drain(struct native_reclaim *r)
{
    unsigned int n, ranges = 0;
    if (!r->held) return;
    if (r->flush) {
        flush_tlb_all();
        atomic64_inc(&reclaim_tlb_flushes);
        r->flush = false;
    }
    sort(r->held, r->count, sizeof(*r->held), reclaim_compare, NULL);
    for (n = 0; n < r->count; n++) {
        struct page *page = r->held[n];
        u64 gpa = page_to_phys(page);
        /* A concurrent GUP may have acquired the old page before replacement.
         * Removal + the TLB barrier close that route; retain its contents. */
        if (page_count(page) != 1 || page_mapped(page)) {
            atomic64_inc(&reclaim_skipped);
            continue;
        }
        if (ranges && le64_to_cpu(r->wire[4 + 2*(ranges-1)]) +
            le64_to_cpu(r->wire[5 + 2*(ranges-1)]) == gpa) {
            r->wire[5 + 2*(ranges-1)] += cpu_to_le64(PAGE_SIZE);
        } else {
            if (ranges == IDAX_RECLAIM_RANGES) {
                reclaim_notify(r, ranges); ranges = 0;
            }
            r->wire[4 + 2*ranges] = cpu_to_le64(gpa);
            r->wire[5 + 2*ranges++] = cpu_to_le64(PAGE_SIZE);
        }
    }
    reclaim_notify(r, ranges);
    for (n = 0; n < r->count; n++) put_page(r->held[n]);
    r->count = 0;
}

static void reclaim_begin(struct native_reclaim *r, struct idax_device *d)
{
    r->dev = d;
    if (!direct_pfn) return;
    r->capacity = 256;
    r->held = kvmalloc_array(r->capacity, sizeof(*r->held), GFP_KERNEL);
    if (r->held)
        r->wire = dma_alloc_coherent(&d->pci->dev, IDAX_RECLAIM_BYTES,
                                     &r->dma, GFP_KERNEL);
    if (r->wire) lru_add_drain_all();
    if (!r->wire) {
        kvfree(r->held); r->held = NULL;
        atomic64_inc(&reclaim_errors);
    }
}

static void reclaim_room(struct native_reclaim *r, unsigned int count)
{
    struct page **grown;
    unsigned int capacity;
    if (!r || !r->held || r->count + count <= r->capacity) return;
    capacity = min_t(unsigned int, r->capacity * 2, RECLAIM_HELD_PAGES);
    grown = capacity > r->capacity ? kvrealloc(r->held,
        array_size(capacity, sizeof(*r->held)), GFP_NOFS) : NULL;
    if (grown) { r->held = grown; r->capacity = capacity; }
    else reclaim_drain(r);
}

static void reclaim_end(struct native_reclaim *r)
{
    reclaim_drain(r);
    if (r->wire)
        dma_free_coherent(&r->dev->pci->dev, IDAX_RECLAIM_BYTES, r->wire, r->dma);
    kvfree(r->held);
}
