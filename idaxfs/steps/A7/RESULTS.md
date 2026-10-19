# A7 实测结果

2026-10-19，`cargo test --offline --test a7 -- --nocapture`：1 passed，0 failed，0 ignored。
8 个并发子实例、孙实例、延迟实例与父继续写全部通过。
分叉后的 upper 文件均为 0B；兄弟读相同封层页使用相同 inode/offset；孙实例保留祖先页
身份；所有分支修改同一逻辑页互相隔离。未修改静态数据复制量为 0。
