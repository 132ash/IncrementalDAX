// SPDX-License-Identifier: GPL-2.0-only
/* Exercise the VFS metadata predicate on a private, memory-only inode. */
#include <linux/fs.h>
#include <linux/iversion.h>
#include <linux/module.h>
#include <linux/slab.h>

#define CHECK(test) do { \
    if (!(test)) { \
        pr_err("p11_metadata_check: failed line %u: %s\n", __LINE__, #test); \
        ret = -EINVAL; goto out; \
    } \
    ++checks; \
} while (0)

static int __init metadata_check_init(void)
{
    struct super_block *sb = kzalloc(sizeof(*sb), GFP_KERNEL);
    struct inode *inode = kzalloc(sizeof(*inode), GFP_KERNEL);
    struct file *file = kzalloc(sizeof(*file), GFP_KERNEL);
    struct timespec64 now, after;
    unsigned int checks = 0, attempts;
    bool needed = true;
    int ret = -ENOMEM;

    if (!sb || !inode || !file)
        goto free;
    inode_init_once(inode);
    init_rwsem(&inode->i_rwsem);
    inode->i_sb = sb;
    inode->i_mode = S_IFREG | 0600;
    inode->i_flags = S_NOSEC;
    sb->s_flags = SB_I_VERSION;
    sb->s_time_gran = 1;
    sb->s_time_min = S64_MIN;
    sb->s_time_max = S64_MAX;
    file->f_inode = inode;
    inode_lock_shared(inode);
    ret = 0;

    /* Retry only when the coarse clock crossed a tick during the assertion. */
    for (attempts = 0; attempts != 1000; ++attempts) {
        now = current_time(inode);
        inode_set_mtime_to_ts(inode, now);
        inode_set_ctime_to_ts(inode, now);
        inode_set_iversion(inode, 19);
        needed = file_modified_needed(file);
        after = current_time(inode);
        if (timespec64_equal(&now, &after))
            break;
    }
    CHECK(attempts != 1000);
    CHECK(!needed);

    /* Querying a version requires a later write to increment it, including
     * writes whose timestamps remain inside the same coarse clock tick. */
    inode_set_iversion_queried(inode, 19);
    CHECK(file_modified_needed(file));
    inode_set_iversion(inode, 19);
    inode->i_mtime_sec--;
    CHECK(file_modified_needed(file));
    inode_set_mtime_to_ts(inode, now);
    inode->i_ctime_sec--;
    CHECK(file_modified_needed(file));

    /* VFS deliberately suppresses time/version updates for either flag,
     * but privilege removal must still be requested when NOSEC is absent. */
    inode_set_iversion_queried(inode, 19);
    inode->i_flags |= S_NOCMTIME;
    CHECK(!file_modified_needed(file));
    inode->i_flags &= ~S_NOCMTIME;
    file->f_mode |= FMODE_NOCMTIME;
    CHECK(!file_modified_needed(file));
    inode->i_flags &= ~S_NOSEC;
    CHECK(file_modified_needed(file));
    inode->i_flags |= S_NOSEC;
    file->f_mode &= ~FMODE_NOCMTIME;

    /* A queried multigrain ctime retains its fine-grained update rule. */
    inode_set_iversion(inode, 19);
    inode->i_opflags |= IOP_MGTIME;
    inode_set_mtime_to_ts(inode, now);
    inode_set_ctime_to_ts(inode, now);
    inode->i_ctime_nsec |= I_CTIME_QUERIED;
    CHECK(file_modified_needed(file));
    pr_info("p11_metadata_check: passed %u checks\n", checks);
out:
    inode_unlock_shared(inode);
free:
    kfree(file);
    kfree(inode);
    kfree(sb);
    return ret;
}

static void __exit metadata_check_exit(void) {}
module_init(metadata_check_init);
module_exit(metadata_check_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("P11 VFS timestamp, security and i_version predicate checks");
