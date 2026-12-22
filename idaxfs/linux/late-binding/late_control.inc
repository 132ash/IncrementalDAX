// SPDX-License-Identifier: GPL-2.0-only
#include <linux/idax_late.h>

static const struct kernel_param_ops late_mode_ops = {
	.set = idax_late_set, .get = param_get_uint,
};
static const struct kernel_param_ops late_stats_ops = { .get = idax_late_stats };
module_param_cb(late_mode, &late_mode_ops, &idax_late_mode, 0600);
module_param_cb(late_stats, &late_stats_ops, NULL, 0400);

u64 idax_late_mmio(struct super_block *sb, u64 request)
{
	struct native_catalog *catalog = READ_ONCE(sb->s_idax_catalog);

	if (!catalog || !catalog->dev->control)
		return 2;
	writeq(request, catalog->dev->control + 80);
	return readq(catalog->dev->control + 80);
}
