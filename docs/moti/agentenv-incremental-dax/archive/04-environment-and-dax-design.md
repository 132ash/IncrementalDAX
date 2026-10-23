# A9–A13 环境与实现文档导航

本文已拆为两份文档：

- [04：已准备的环境](../reference/04-prepared-environment.md)：实际安装、目录布局、构建/启动命令和验证结果。
- [05：DAX 实现计划](../design/05-dax-implementation-plan.md)：guest 文件系统、设备映射、COW、mmap、checkpoint 和后台准备的待开发协议。

所有开发工作统一位于 `/home/shao/IncrementalDAX_moti/incremental-dax`。
修改的是 guest 内核，宿主内核和引导配置保持原状。
