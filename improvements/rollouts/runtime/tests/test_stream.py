"""Compile the actual stream gates with a tagged xarray and simulated read completions."""
import subprocess

from evaluation.setup import demand_build, firstread_build, indexed_build, standard_build, stream_build
from improvements.rollouts.runtime.tests.test_firstread import MOCK, fragment, function

HARNESS = r"""
#include <errno.h>
#include <sys/types.h>
#define standard_enabled(feature) (enabled && (feature) == STANDARD_READ)
#define PAGE_ALIGNED(pos) (((pos) & (PAGE_SIZE - 1)) == 0)
#define iov_iter_count(iter) ((iter)->count)
static bool native = true, short_read;
#define mapping_idax_native(m) (native)
struct file { struct address_space *f_mapping; struct {u64 idax_stream;} f_ra; };
struct kiocb { struct file *ki_filp; u64 ki_pos; };
struct iov_iter { u64 count; };
static unsigned standard_installed_hits;
static int block_resolve(struct address_space *m, pgoff_t i, pgoff_t end) { return 42; }
static int standard_single(struct address_space *m, pgoff_t i) { return 43; }
"""

CASES = r"""
/* Preserve the real legacy clamp and request selector. */
static void predict(bool reading, unsigned requested, unsigned available) {
    struct address_space *mapping = &file_mapping;
    struct native_entry *e = entries;
    struct native_source *s = &source;
    unsigned predicted = requested, pages = available, index = 0, chosen = 16;
    bool standard_prefault = true, exec_bounded_hints = true, executable = false;
    u64 offset = binding.base;
    /* PREDICT */
}
static int lookup(u64 pos, unsigned bytes) {
    struct file f = { .f_mapping = &file_mapping };
    struct kiocb io = { &f, pos };
    struct iov_iter to = { bytes };
    return standard_resolve(&io, &to, &catalog, inode.size, (pos+bytes+PAGE_SIZE-1)>>PAGE_SHIFT);
}
static void consume(unsigned index, bool record_read, unsigned copied) {
    struct native_entry *e = xa_load(&file_mapping.i_pages,index);
    struct address_space *mapping = &file_mapping;
    u64 old = stream, *word = &stream;
    bool track = true;
    /* ADVANCE */
}
int main(void) {
    entries[0] = (struct native_entry){&source, 0, 4096+32, 6};
    for (unsigned i=0; i<64; i++) file_mapping.i_pages.slots[i] = entries;
    count_writes = true;
    assert(lookup(0, PAGE_SIZE) == -ENODATA && standard_installed_hits == 1);
    assert(lookup(1, PAGE_SIZE) == 42 && lookup(0, PAGE_SIZE-1) == 42);
    assert(lookup(0, PAGE_SIZE*2) == 42 && lookup(64*PAGE_SIZE, PAGE_SIZE) == 42);
    file_mapping.i_pages.slots[0] = &inode;
    assert(lookup(0, PAGE_SIZE) == 42);
    file_mapping.i_pages.slots[0] = entries;
    inode.size = PAGE_SIZE-1;
    assert(lookup(0, PAGE_SIZE) == 42);
    inode.size = 64*PAGE_SIZE;
    source.hot = false;
    assert(lookup(0, PAGE_SIZE) == 42 && standard_installed(&file_mapping, 0, false));
    source.hot = true;
    source.window_token = true; assert(lookup(0, PAGE_SIZE) == 42); source.window_token = false;
    source.extent.generation--; assert(lookup(0, PAGE_SIZE) == 42); source.extent.generation++;
    source.extent.binding++; assert(lookup(0, PAGE_SIZE) == 42); source.extent.binding--;
    source.binding = NULL; assert(lookup(0, PAGE_SIZE) == 42); source.binding = &binding;
    enabled = false; assert(lookup(0, PAGE_SIZE) == 42); enabled = true;
    native = false; assert(lookup(0, PAGE_SIZE) == 42); native = true;
    short_read = true; assert(lookup(0, PAGE_SIZE) == 42); short_read = false;
    standard_read_opt = 0; assert(lookup(0, PAGE_SIZE) == 42); standard_read_opt = 1;
    assert(standard_installed_hits == 1);
    consume(0,true,PAGE_SIZE); consume(1,false,PAGE_SIZE);
    assert(!calls && !stream);
    consume(2,true,PAGE_SIZE); consume(3,true,PAGE_SIZE);
    expect(5,4,16);
    consume(4,true,PAGE_SIZE-1);
    assert(!calls && !stream);
    source.hot = false;
    consume(0,false,PAGE_SIZE); consume(1,false,PAGE_SIZE);
    expect(5,2,16);
    predict(true, 16, 64); expect(0, 0, 16);
    predict(true, 17, 64); expect(5, 0, 17);
    predict(true, 128, 64); expect(5, 0, 64);
    predict(false, 64, 64); expect(0, 0, 64);
    inode.size = PAGE_SIZE * 12 + 33;
    predict(true, 64, 64); expect(0, 0, 12);
    inode.size = PAGE_SIZE * 64;
    enabled = false; predict(true, 32, 64); expect(0, 0, 32);
    enabled = true;
    source.extent.generation++; predict(true, 64, 64); assert(!calls);
    return 0;
}
"""


def test_revisited_handoff_pages_and_fallbacks(tmp_path):
    driver = indexed_build.driver(tmp_path)
    for patch in (firstread_build.PATCH, stream_build.PATCH, demand_build.PATCH):
        standard_build.apply(tmp_path, patch)
    stream = (driver / "standard_stream.inc").read_text()
    cache = (driver / "native_cache.c").read_text()
    read = function(cache, "ssize_t idax_cache_read(")
    gate = fragment(read[read.index("observe_access(e, 1"):], "if (track)", "entry_put(e)")
    prepare = function(cache, "static int entry_prepare(")
    predict = fragment(prepare, "if (standard_prefault)", "\n        }\ndirect:")
    src = "".join([
        # entry_prepare may submit an empty range. Mirror entry_predict's
        # early return before recording any calls to the device.
        MOCK.replace("    assert(s == &source", "    if (n < 2) return;\n    assert(s == &source"),
        HARNESS,
        fragment(cache, "#define STANDARD_BULK", "\n") + "\n",
        function(cache, "static unsigned long entry_pfn("),
        function(stream, "static bool standard_installed("),
        function(stream, "static int standard_resolve("),
        function(stream, "static pgoff_t standard_limit("),
        function(stream, "static unsigned int standard_legacy_pages("),
        function(stream, "static void standard_advance("),
        CASES.replace("/* ADVANCE */", gate).replace("/* PREDICT */", predict),
    ])
    binary = tmp_path / "stream"
    subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Werror", "-O2", "-I", driver, "-x", "c", "-",
                    "-o", binary], input=src, text=True, cwd=tmp_path, check=True)
    subprocess.run([binary], cwd=tmp_path, check=True, timeout=5)
