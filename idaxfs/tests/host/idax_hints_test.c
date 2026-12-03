/* Exercise the production interval cache with the kernel's userspace rbtree. */
#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdatomic.h>
#include <linux/list.h>
#include <linux/rbtree.h>
typedef u64 gfn_t;
typedef pthread_mutex_t spinlock_t;
#define spin_lock_init(p) assert(!pthread_mutex_init(p, NULL))
#define spin_lock(p) assert(!pthread_mutex_lock(p))
#define spin_unlock(p) assert(!pthread_mutex_unlock(p))
#define lockdep_assert_held(p) ((void)(p))
static size_t allocations;
static bool fail_allocation;
void *kmalloc(size_t bytes, gfp_t flags)
{
    (void)flags;
    if (fail_allocation) return NULL;
    void *p = malloc(bytes);
    if (p) allocations++;
    return p;
}
void kfree(void *p) { if (p) { allocations--; free(p); } }
#include "hint_types.h"
static size_t ksize(const void *p) { (void)p; return sizeof(struct kvm_idax_hint); }
struct kvm { pthread_mutex_t slots_lock; struct { struct kvm_idax_hint_cache idax_hints; } arch; };
#include "idax_hints.h"

static struct kvm vm;
static void remember(u64 owner, u64 gen, gfn_t first, gfn_t end)
{
    spin_lock(&vm.slots_lock);
    assert(!idax_hint_remember(&vm, owner, gen, first, end, true));
    spin_unlock(&vm.slots_lock);
}
static void clear(void)
{
    spin_lock(&vm.slots_lock);
    idax_hint_forget(&vm, 1024, 0, 0, ~(gfn_t)0);
    spin_unlock(&vm.slots_lock);
    assert(!allocations && !vm.arch.idax_hints.count && !vm.arch.idax_hints.bytes);
}
static void invariant(void)
{
    struct kvm_idax_hint_cache *c = &vm.arch.idax_hints;
    struct kvm_idax_hint *h;
    struct rb_node *node;
    unsigned int nodes = 0, fifo = 0;
    u64 end = 0;
    for (node = rb_first(&c->ranges); node; node = rb_next(node)) {
        h = rb_entry(node, struct kvm_idax_hint, node);
        assert(h->first >= end && h->end > h->first);
        assert(idax_hint_pages(&vm, h->first) == min_t(u64, 16, h->end - h->first));
        end = h->end;
        nodes++;
    }
    list_for_each_entry(h, &c->fifo, fifo) fifo++;
    assert(nodes == c->count && fifo == nodes && nodes == allocations);
    assert(c->bytes == nodes * sizeof(*h) && nodes <= IDAX_HINT_LIMIT);
}
static void lifecycle(void)
{
    remember(1, 1, 100, 108); remember(1, 1, 116, 120);
    remember(1, 1, 108, 116);
    assert(vm.arch.idax_hints.count == 1);
    assert(idax_hint_pages(&vm, 100) == 16 && idax_hint_pages(&vm, 115) == 5);
    fail_allocation = true;
    remember(1, 1, 100, 108); remember(1, 1, 120, 124);
    assert(idax_hint_remember(&vm, 1, 1, 200, 208, true) == -ENOMEM);
    fail_allocation = false;
    remember(1, 2, 108, 112);
    assert(idax_hint_pages(&vm, 100) == 1 && idax_hint_pages(&vm, 108) == 4);
    idax_hint_forget(&vm, 1, 1, 0, 1000);
    assert(idax_hint_pages(&vm, 108) == 4);
    idax_hint_forget(&vm, 1, 2, 110, 111);
    assert(idax_hint_pages(&vm, 108) == 1);
    remember(2, 5, 108, 116);
    assert(idax_hint_pages(&vm, 108) == 8);
    invariant(); clear();
}
static void bounded(void)
{
    for (unsigned int n = 0; n < IDAX_HINT_LIMIT; n++) remember(1, 1, n * 32, n * 32 + 16);
    remember(1, 1, 0, 16); /* A used interval becomes the newest entry. */
    remember(2, 9, 200000, 200008);
    assert(vm.arch.idax_hints.count == IDAX_HINT_LIMIT);
    assert(vm.arch.idax_hints.evictions == 1);
    assert(idax_hint_pages(&vm, 0) == 16 && idax_hint_pages(&vm, 32) == 1);
    invariant(); clear();
}
static void independent_aliases(void)
{
    for (unsigned int n = 0; n < 3; n++)
        assert(!idax_hint_remember(&vm, 1, 5, 100 + n * 16, 116 + n * 16, false));
    assert(vm.arch.idax_hints.count == 3);
    idax_hint_forget(&vm, 1, 5, 116, 132);
    assert(vm.arch.idax_hints.count == 2);
    assert(idax_hint_pages(&vm, 100) == 16 && idax_hint_pages(&vm, 132) == 16);
    assert(idax_hint_pages(&vm, 116) == 1 && idax_hint_pages(&vm, 99) == 1);
    assert(idax_hint_pages(&vm, 148) == 1);
    assert(!idax_hint_remember(&vm, 2, 8, 116, 132, false));
    idax_hint_forget(&vm, 1, 5, 0, 1000);
    assert(idax_hint_pages(&vm, 116) == 16 && vm.arch.idax_hints.count == 1);
    invariant(); clear();
}
static void snapshot(void)
{
    u64 rows[3][4] = {0}, second[3][4] = {0};
    assert(idax_hint_export(&vm, rows, 3) == 0);
    assert(!idax_hint_remember(&vm, 2, 7, 100, 116, false));
    assert(!idax_hint_remember(&vm, 2, 7, 116, 132, false));
    remember(4, 9, 500, 520);
    assert(idax_hint_export(&vm, rows, 2) == -ENOSPC && !rows[0][0]);
    assert(idax_hint_export(&vm, rows, 3) == 3);
    assert(rows[0][0] == 2 && rows[0][1] == 7 && rows[0][2] == 100 && rows[0][3] == 116);
    assert(rows[1][2] == 116 && rows[1][3] == 132 && rows[2][0] == 4);
    clear();
    for (unsigned int n = 0; n < 3; n++)
        assert(!idax_hint_remember(&vm, rows[n][0], rows[n][1], rows[n][2], rows[n][3], false));
    assert(idax_hint_export(&vm, second, 3) == 3);
    for (unsigned int n = 0; n < 3; n++)
        for (unsigned int k = 0; k < 4; k++) assert(rows[n][k] == second[n][k]);
    idax_hint_forget(&vm, 2, 7, 116, 132);
    assert(idax_hint_pages(&vm, 100) == 16 && idax_hint_pages(&vm, 116) == 1);
    remember(2, 8, 116, 132);
    assert(rows[1][1] == 7); /* A retained cut keeps its own generation. */
    invariant(); clear();
}
static u64 sequence = 17;
static u64 next_value(void) { sequence = sequence * 6364136223846793005ULL + 1; return sequence; }
static void coverage(void)
{
    unsigned int owner[2048] = {0};
    for (unsigned int n = 0; n < 12000; n++) {
        unsigned int first = next_value() % 2000, size = 2 + (next_value() % 32);
        unsigned int who = 1 + (next_value() % 5);
        remember(who, 1, first, first + size);
        for (unsigned int p = first; p < first + size; p++) owner[p] = who;
        if (!(n % 97)) {
            invariant();
            struct rb_node *node;
            for (node = rb_first(&vm.arch.idax_hints.ranges); node; node = rb_next(node)) {
                struct kvm_idax_hint *h = rb_entry(node, struct kvm_idax_hint, node);
                for (u64 p = h->first; p < h->end; p++) assert(owner[p] == h->index);
            }
        }
    }
    clear();
}
static atomic_bool done;
static void *reader(void *arg)
{
    u64 step = (uintptr_t)arg;
    while (!atomic_load(&done)) {
        unsigned int pages = idax_hint_pages(&vm, (step++ * 17) % 20000);
        assert(pages >= 1 && pages <= 16);
    }
    return NULL;
}
static void concurrency(void)
{
    pthread_t readers[4];
    for (unsigned int n = 0; n < 4; n++) assert(!pthread_create(&readers[n], NULL, reader, (void *)(uintptr_t)n));
    for (unsigned int n = 0; n < 12000; n++) {
        remember(1, n / 1000 + 1, (n % 500) * 32, (n % 500) * 32 + 16);
        if (n % 1000 == 999) {
            spin_lock(&vm.slots_lock);
            idax_hint_forget(&vm, 1, n / 1000 + 1, 0, 20000);
            spin_unlock(&vm.slots_lock);
        }
    }
    atomic_store(&done, true);
    for (unsigned int n = 0; n < 4; n++) assert(!pthread_join(readers[n], NULL));
    invariant(); clear();
}
int main(void)
{
    spin_lock_init(&vm.slots_lock);
    idax_hints_init(&vm.arch.idax_hints);
    lifecycle(); bounded(); independent_aliases(); snapshot(); coverage(); concurrency();
    puts("PASS: ranges, generations, eviction, snapshot/replay, allocation failure, ownership, concurrent retirement");
    return 0;
}
