"""Exercise the patched guest stream and range checks without a VM.

The mock has one inode with contiguous 64-page handoff entries. Lock release
and cmpxchg can inject deterministic races. It does not model KVM residency.
"""
import importlib.util
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from IDAX_sandbox.scripts.prepare import ROOT

DRIVER = ROOT.parent / "idaxfs/linux/idax"


def patched_driver(work, *features):
    """Stage the guest adapter and just the patches exercised by the two C tests."""
    target = work / "drivers/block/idax"
    target.mkdir(parents=True)
    for source in DRIVER.iterdir():
        if source.suffix in (".c", ".inc", ".h"):
            shutil.copy2(source, target)
    (work / "src").symlink_to(ROOT / "src")
    (work / "build/integrated/patches").mkdir(parents=True)
    spec = importlib.util.spec_from_file_location("guest", ROOT / "scripts/apply-guest.py")
    guest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guest)
    guest.ROOT, guest.TARGET, guest.LAST = work, target, work / "last"
    guest.main()
    patches = DRIVER / "standard-kvm"
    for name in ("standard_stream.h", "standard_stream.inc"):
        shutil.copy2(patches / name, target)
    for name in ("guest", "fast", "sequential", "firstread", *features):
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", patches / f"{name}.patch"],
                       cwd=work, check=True)
    return target


def fragment(text, start, end):
    first = text.index(start)
    return text[first:text.index(end, first)]


def function(text, signature):
    return fragment(text, signature, "\n}") + "\n}\n"


MOCK = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
typedef uint64_t u64;
typedef unsigned long pgoff_t;
#include "standard_stream.h"
#define U32_MAX UINT32_MAX
#define PAGE_SHIFT 12
#define PAGE_SIZE (1UL << PAGE_SHIFT)
#define offset_in_page(x) ((x) & (PAGE_SIZE - 1))
#define min(a,b) ((a) < (b) ? (a) : (b))
#define max(a,b) ((a) > (b) ? (a) : (b))
#define min_t(t,a,b) min((t)(a), (t)(b))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x) = (v))
#define atomic64_inc(p) (++*(p))
enum { VM_READ = 1, VM_WRITE = 2, VM_EXEC = 4, VM_MAYSHARE = 8, IOCB_DIRECT = 1 };
struct vm_area_struct { unsigned vm_flags; u64 vm_pgoff, vm_start, vm_end; };
struct idax_extent { u64 binding, generation; };
struct native_binding { struct idax_extent extent; u64 base, length; };
struct device { u64 physical; };
struct native_source {
    struct device *dev;
    struct native_binding *binding;
    struct idax_extent extent;
    bool hot, window_token;
};
struct native_entry { struct native_source *source; pgoff_t index, pfn; unsigned order; };
struct catalog_extent { struct native_binding *binding; u64 logical, offset, length; };
struct catalog_inode {
    u64 generation, resolved_epoch, first, last;
    unsigned count;
    bool dirty;
    struct catalog_extent *extents;
};
struct xarray { void *slots[1024]; };
struct native_catalog { u64 epoch; struct xarray inodes; };
struct super_block { struct native_catalog *s_idax_catalog; };
struct inode { struct super_block *i_sb; u64 i_ino, i_generation, size; };
struct address_space { struct inode *host; struct xarray i_pages; };
static struct catalog_inode ci = {.generation = 3};
static struct native_catalog catalog = {.epoch = 7, .inodes.slots = {&ci}};
static struct super_block sb = {&catalog};
static struct inode inode = {&sb, 0, 3, 1024 * PAGE_SIZE};
static struct address_space file_mapping = {.host = &inode};
static struct device dev = {4096 * PAGE_SIZE};
static struct native_binding binding = {{5, 9}, 32 * PAGE_SIZE, 1024 * PAGE_SIZE};
static struct native_source source = {&dev, &binding, {5, 9}, true, false};
static struct native_entry entries[16];
static bool rotate, conflict, count_writes, enabled = true;
static unsigned standard_read_opt = 1, standard_short_skips;
static u64 stream, last_limit;
#define i_size_read(i) ((i)->size)
#define catalog_dirty_first(i) ((i)->first)
#define catalog_dirty_last(i) ((i)->last)
#define mutex_trylock(lock) true
#define mutex_unlock(lock) do { if (rotate) catalog.epoch++; } while (0)
#define xa_lock_irq(a) ((void)0)
#define xa_unlock_irq(a) ((void)0)
#define xa_load(a,i) ((a)->slots[(i) % 1024])
#define xa_is_value(v) ((v) != &inode)
#define entry_value(e) (e)
#define value_entry(v) (v)
#define XA_PRESENT 1
static void *xa_find(struct xarray *a, unsigned long *i, u64 last, unsigned mark) {
    last_limit = last + 1;
    while (*i <= last && !xa_load(a, *i)) ++*i;
    return *i <= last ? xa_load(a, *i) : NULL;
}
static u64 cmpxchg(u64 *word, u64 old, u64 next) {
    if (conflict) *word = 23;
    u64 observed = *word;
    if (old == observed) *word = next;
    return observed;
}
static unsigned calls, op, pages;
static u64 offset;
static void entry_predict(struct native_source *s, u64 off, unsigned n, unsigned code) {
    assert(s == &source && n >= 2 && n <= 512);
    ++calls; op = code; pages = n; offset = off;
}
static void expect(unsigned code, unsigned index, unsigned n) {
    assert(calls == 1 && op == code && pages == n && offset == binding.base + index * PAGE_SIZE);
    calls = 0;
}
"""


CASES = r"""
/* Use the actual caller's gate and byte-to-page conversion. */
#define standard_enabled(feature) (enabled && (feature) == STANDARD_READ)
#define iov_iter_count(i) ((i)->count)
static void read_at(u64 pos, u64 bytes_requested, bool record_read, unsigned flags) {
    struct { u64 ki_pos; unsigned ki_flags; } io = {pos, flags}, *iocb = &io;
    struct { u64 count; } it = {bytes_requested}, *iter = &it;
    struct address_space *mapping = &file_mapping;
    pgoff_t index = pos >> PAGE_SHIFT;
    struct native_entry *e = xa_load(&mapping->i_pages, index);
    u64 size = inode.size, *word = &stream;
    /* BULK_GATE */
    /* BULK_CALL */
}

static void bulk_reads(void) {
    read_at(0, 4*PAGE_SIZE-1, true, 0);
    read_at(0, 4*PAGE_SIZE, false, 0);
    read_at(0, 4*PAGE_SIZE, true, IOCB_DIRECT);
    source.hot = false; read_at(0, 4*PAGE_SIZE, true, 0); source.hot = true;
    source.window_token = true; read_at(0, 4*PAGE_SIZE, true, 0); source.window_token = false;
    enabled = false; read_at(0, 4*PAGE_SIZE, true, 0); enabled = true;
    assert(!calls && !stream);
    inode.size = 11*PAGE_SIZE + 17;
    read_at(8*PAGE_SIZE, 8*PAGE_SIZE, true, 0);
    assert(!calls && !stream);
    read_at(7*PAGE_SIZE + 33, 8*PAGE_SIZE, true, 0);
    expect(5, 7, 4);
    inode.size = 1024*PAGE_SIZE;
    read_at(0, 800*PAGE_SIZE, true, 0);
    expect(5, 0, 512);
    for (unsigned i = 64; i < 512; i += 64)
        read_at(i*PAGE_SIZE, (800-i)*PAGE_SIZE, true, 0);
    assert(!calls);
    read_at(512*PAGE_SIZE, 288*PAGE_SIZE, true, 0);
    expect(5, 512, 288);
    /* A bulk window is not evidence of a consecutive single-page read. */
    standard_advance(&file_mapping, &entries[12], &stream, stream, 800, NULL);
    assert(!calls);
    standard_advance(&file_mapping, &entries[12], &stream, stream, 801, NULL);
    expect(5, 802, 16);
}

static void boundaries(void) {
    stream = 0;
    entries[2].pfn++;
    read_at(60*PAGE_SIZE, 256*PAGE_SIZE, true, 0);
    expect(5, 60, 68);
    entries[2].pfn--;
    catalog.epoch++;
    file_mapping.i_pages.slots[64] = &inode; /* ordinary folio */
    read_at(60*PAGE_SIZE, 256*PAGE_SIZE, true, 0);
    expect(5, 60, 4);
    file_mapping.i_pages.slots[64] = &entries[1];
    ci.dirty = true; ci.first = 17*PAGE_SIZE; ci.last = 21*PAGE_SIZE;
    read_at(0, 128*PAGE_SIZE, true, 0);
    expect(5, 0, 17);
    ci.dirty = false;
    stream = 0;
    binding.extent.generation++;
    read_at(0, 8*PAGE_SIZE, true, 0);
    binding.extent.generation--;
    rotate = true; read_at(0, 8*PAGE_SIZE, true, 0); rotate = false;
    assert(!calls && !stream);
    conflict = true; read_at(0, 8*PAGE_SIZE, true, 0); conflict = false;
    assert(!calls && stream == 23);
    catalog.epoch = 4095;
    read_at(0, 8*PAGE_SIZE, true, 0);
    expect(5, 0, 8);
    catalog.epoch = 4096;
    read_at(0, 8*PAGE_SIZE, true, 0);
    assert(!calls);
    catalog.epoch = 8;
    inode.size = (1ULL << 32) * PAGE_SIZE;
    entries[15].index = (1ULL << 32) - 64;
    read_at(inode.size - 4*PAGE_SIZE, 4*PAGE_SIZE, true, 0);
    assert(!calls);
    entries[15].index = 960;
    inode.size = 1024*PAGE_SIZE;
}

static void fault(struct vm_area_struct *v, unsigned i) {
    standard_advance(&file_mapping, &entries[i/64], &stream, stream, i, v);
}
static void mappings(void) {
    struct vm_area_struct v = {VM_READ | VM_MAYSHARE, 7, 0, 800*PAGE_SIZE};
    stream = 0;
    fault(&v, 7); expect(6, 7, 57);
    fault(&v, 64); expect(6, 64, 512);
    fault(&v, 128); assert(!calls);
    catalog.epoch++;
    fault(&v, 192); expect(6, 192, 64);
    v.vm_end = 260*PAGE_SIZE;
    fault(&v, 256); expect(6, 256, 11);
    stream = 0;
    source.hot = false;
    fault(&v, 7); expect(6, 7, 9);
    source.hot = true;
    unsigned excluded[] = {VM_READ, VM_READ | VM_MAYSHARE | VM_EXEC,
                           VM_READ | VM_MAYSHARE | VM_WRITE};
    for (unsigned i = 0; i < 3; i++) {
        v.vm_flags = excluded[i];
        stream = 0;
        fault(&v, 7); assert(!calls && last_limit == 16);
        fault(&v, 16); assert(!calls && last_limit == 32);
    }
}
int main(void) {
    for (unsigned i = 0; i < 16; i++) {
        entries[i] = (struct native_entry){&source, 64*i, 4096+32+64*i, 6};
        for (unsigned j = 0; j < 64; j++) file_mapping.i_pages.slots[64*i+j] = &entries[i];
    }
    bulk_reads();
    boundaries();
    mappings();
    return 0;
}
"""


def test_firstread():
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        driver = patched_driver(work)
        cache = (driver / "native_cache.c").read_text()
        stream = (driver / "standard_stream.inc").read_text()
        read = function(cache, "ssize_t idax_cache_read(")
        gate = fragment(read, "bool bulk =", ";") + ";"
        call = fragment(read, "if (bulk && record_read)", "copied = copy_to_iter")
        source = "".join([
            MOCK,
            fragment(cache, "#define STANDARD_BULK", "\n") + "\n",
            function(cache, "static unsigned long entry_pfn("),
            function(stream, "static pgoff_t standard_limit("),
            function(stream, "static void standard_bulk("),
            function(stream, "static void standard_advance("),
            CASES.replace("/* BULK_GATE */", gate).replace("/* BULK_CALL */", call),
        ])
        binary = work / "firstread"
        subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Werror", "-O2", "-I", driver,
                        "-x", "c", "-", "-o", binary], input=source, text=True, cwd=work, check=True)
        subprocess.run([binary], cwd=work, check=True, timeout=5)
