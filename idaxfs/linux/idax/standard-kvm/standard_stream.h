// SPDX-License-Identifier: GPL-2.0-only
/* No address or authority survives a call. The existing per-open / per-VMA
 * word holds the catalog epoch, next observed page (or fault-around boundary),
 * remaining advice, and growth stage. Keep the low ten bits compatible with
 * the existing filemap fault-around activation heuristic. */
#define STANDARD_READ 1
#define STANDARD_MMAP 2
#define STANDARD_HINT_READ 5
#define STANDARD_HINT_MMAP 6

struct standard_step {
    unsigned int stage;
    unsigned int ahead;
    unsigned int request;
};

static inline struct standard_step standard_next(u64 old, u64 epoch, u64 index,
                                                  unsigned int step, bool fault)
{
    unsigned int stage = old & 1023;
    unsigned int ahead = (old >> 10) & 1023;
    struct standard_step next = { .stage = 1 };

    if (epoch >= 4096 || index + step > 0xffffffffULL)
        return (struct standard_step){0};
    if (!old || (old >> 52) != epoch || ((old >> 20) & 0xffffffffULL) != index) {
        /* Only the visible fault has an immediate window. A lone pread
         * never predicts anything beyond the page it actually consumed. */
        next.request = fault ? step : 0;
    } else if ((fault && ahead) || ahead > step) {
        next.stage = stage;
        next.ahead = ahead > step ? ahead - step : 0;
    } else {
        next.stage = stage < 16 ? 16 : stage < 64 ? 64 : 512;
        next.request = next.stage;
    }
    return next;
}

static inline u64 standard_commit(struct standard_step step, u64 epoch, u64 next,
                                  unsigned int span, unsigned int issued)
{
    if (!step.stage)
        return 0;
    /* A short physical run does not prove that a larger forecast is useful.
     * Fault windows advance by PTE span, not by the number of actual touches. */
    if (issued < step.request)
        step.stage = 1;
    if (issued > span)
        step.ahead = issued - span;
    return (epoch << 52) | (next << 20) | (step.ahead << 10) | step.stage;
}
