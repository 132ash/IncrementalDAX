"""Check reporting hooks and run the patched accounting under a simulated zone lock."""
from pathlib import Path
import subprocess


PATCH = (Path(__file__).resolve().parents[3] / "idaxfs/linux/idax/standard-kvm/report.patch")


def fragments():
    result = {}
    for chunk in PATCH.read_text().split("--- a/mm/")[1:]:
        name, body = chunk.split("\n", 1)
        result[name] = "\n".join(line[1:] for line in body.splitlines()
                                 if line.startswith((" ", "+")) and not line.startswith("+++"))
    return result


def test_report_hooks():
    files = fragments()
    assert set(files) == {"page_reporting.h", "mm_init.c", "page_alloc.c", "page_reporting.c"}
    assert "page_reporting_zone_init(zone);" in files["mm_init.c"]
    rm = files["page_alloc.c"]
    assert (rm.index("if (page_reported(page))") < rm.index("page_reporting_remove(zone, order)")
            < rm.index("__ClearPageReported(page)") < rm.index("list_del("))
    report = files["page_reporting.c"]
    assert (report.index("PageBuddy(page) && buddy_order(page) == order && !PageReported(page)")
            < report.index("__SetPageReported(page)") < report.index("report_add_head(page_zone(page)"))
    assert (report.index("spin_lock_irq(&zone->lock)") < report.index("report_all_done(zone, order)")
            < report.index("list_for_each_entry_safe") < report.index("sg_set_page")
            < report.rindex("report_all_done(zone, order)") < report.index("unlock:")
            < report.index("spin_unlock_irq(&zone->lock)"))
    assert "module_param_cb(checkpoint_counts, &checkpoint_counts_ops, NULL, 0444)" in report


def test_report_counts(tmp_path):
    report = fragments()["page_reporting.c"]
    helpers = report[report.index("static unsigned long reported_heads"):
                     report.index("static int checkpoint_counts_get")]
    source = r"""
    #include <assert.h>
    #include <limits.h>
    #include <stdbool.h>
    #include <string.h>
    #define MAX_NUMNODES 2
    #define MAX_NR_ZONES 3
    #define NR_PAGE_ORDERS 11
    typedef unsigned long atomic64_t;
    #define atomic64_inc(p) (++*(p))
    #define unlikely(x) (x)
    #define zone_idx(z) ((z)->index)
    #define zone_to_nid(z) ((z)->node)
    #define lockdep_assert_held(p) assert(*(p))
    struct zone {
        int node, index, lock;
        struct { unsigned long nr_free; } free_area[NR_PAGE_ORDERS];
    };
    """ + helpers + r"""
    int main(void)
    {
        struct zone z = { .node = 1, .index = 1, .lock = 1 };
        struct zone other = { .node = 0, .index = 1, .lock = 1 };
        unsigned long *n = &z.free_area[9].nr_free;
        (void)report_skips; (void)report_visits; (void)report_marks;
        page_reporting_zone_init(&z);
        assert(!report_all_done(&z, 9));
        *n = 3;
        report_add_head(&z, 9);
        report_add_head(&z, 9);
        /* Isolating the last unreported head leaves only reported heads.
         * A putback after a failed device report must reopen the scan. */
        assert(!report_all_done(&z, 9));
        --*n;
        assert(report_all_done(&z, 9));
        ++*n;
        assert(!report_all_done(&z, 9));
        report_add_head(&z, 9);
        assert(report_all_done(&z, 9));
        other.free_area[9].nr_free = 3;
        assert(!report_all_done(&other, 9));
        other.node = 1; other.index = 2;
        assert(!report_all_done(&other, 9));
        z.free_area[8].nr_free = 3;
        assert(!report_all_done(&z, 8));
        /* Merge removes a reported buddy but never marks the larger head. */
        page_reporting_remove(&z, 9);
        --*n;
        z.free_area[10].nr_free++;
        assert(report_all_done(&z, 9) && !report_all_done(&z, 10));
        assert(!report_fallbacks);
        /* Detect underflow, impossible additions and drift at scan time.
         * Each order stays disabled until a new empty zone is initialized. */
        page_reporting_remove(&z, 8);
        report_add_head(&z, 9);
        report_add_head(&z, 10);
        z.free_area[10].nr_free = 0;
        assert(!report_all_done(&z, 10));
        z.free_area[10].nr_free = 1;
        for (int order = 8; order <= 10; order++) {
            assert(!report_all_done(&z, order));
            report_add_head(&z, order);
            page_reporting_remove(&z, order);
            assert(!report_all_done(&z, order));
        }
        assert(report_fallbacks == 3);
        memset(z.free_area, 0, sizeof(z.free_area));
        page_reporting_zone_init(&z);
        *n = 1;
        assert(!report_all_done(&z, 9));
        report_add_head(&z, 9);
        assert(report_all_done(&z, 9));
        return 0;
    }
    """
    exe = tmp_path / "report-counts"
    subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", exe],
                   text=True, input=source, check=True)
    subprocess.run([exe], cwd=tmp_path, check=True)
