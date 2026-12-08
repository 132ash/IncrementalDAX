// The read-only guest census decodes these four fields. Compile this against
// the exact guest configuration before using the observer; no module is loaded.
#include <linux/mm.h>
#include <linux/fs.h>
#include <linux/build_bug.h>

static_assert(sizeof(struct page) == 64);
static_assert(offsetof(struct page, mapping) == 24);
static_assert(offsetof(struct address_space, host) == 0);
static_assert(offsetof(struct inode, i_mode) == 0);
