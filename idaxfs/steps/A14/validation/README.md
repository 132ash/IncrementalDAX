# A14 验证证据索引

最终采用的证据：

- `final/`：最终 dirty 集合及 mmap 写保护实现，basic 小盘压力、KASAN/lockdep、KCSAN。
- `final-alias/`：补充 basic 的 fork/mprotect 只读别名断言，报告含 `fork_readonly_aliases`。
- `final-storage/`：NBD、直接 I/O、active/sealed 重开、预留/空 delta、20 次轮换。
- `final-sharing/`：四 VM，同来源宿主 PFN 与 COW。
- `final-recovery/`：VM 和服务 SIGKILL 后的活动层恢复、独立 reader 与 fsck。
- `final-a12/`、`final-a13/`：最终内核对旧路径的 basic 兼容回归。
- `regression/`：Rust、OverlayBD、Python 及最终宿主入口日志。

其他目录保留开发过程证据，不替代上述最终结果：`mmap-races`、`mmap-fix`、`lock-fix`、`staging-final`、`basic-final` 等是中间版本通过记录；`integration-*`、`local`、`sanitizers` 包含调试失败，原因见 [RESULTS](../RESULTS.md#调试中发现并修复的问题)。

完整镜像和构建产物仍在被忽略的 `runtime/runs/`、`build/`、`target/`。JSON 中的 `work` 保存本机当次目录，日志中不使用内容摘要或 SHA256 校验。
