# Xarray #6992 分支产出

这里保存 R1 OverlayBD 的七条分支 `git diff --binary`。每个文件均与对应分支的 R1 IDAX、R2 IDAX、R2 OverlayBD 输出直接字节比较相等。

主干和 late_1 候选仍有末段 pytest 失败，其余分支的代表性末段测试通过。所有组的工具退出状态和 pytest 计数一致；详细结果见 [task-tests.json](../task-tests.json) 和[完整报告](../../docs/M1-report.md)。原始 stdout/stderr 在 P4 run 各分支的 `results.tar` 中。
