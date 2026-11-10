# 实验配置

本方案为 2026-11-10 更新后的 Agent 文件操作对比，基于当前工作树和 release 构建。实现起点是 `5da5080`，包含普通写入简化、稀疏池按需分配和增量 checkpoint 描述。

## 两边采用相同设置

| 项目 | 配置 |
| --- | --- |
| 系统 | 当前 IDAX；AgentENV OverlayBD＋现有 FLUSH 修复 |
| guest / QEMU | 当前 `kernel-basic`；当前项目 QEMU |
| 每个 VM | 4 vCPU、3 GiB 普通 RAM、1 GiB ext4 数据盘、4 KiB 文件系统块 |
| CPU | 第 i 个 VM 使用宿主 `2+8i, 4+8i, 6+8i, 8+8i`；控制器和后端使用 `34,36,38,40,42` |
| guest 命令 | 顺序启动独立工具进程，固定在 guest CPU 0 |
| IO | ublk、virtio-blk `cache=none`、ext4 `noatime`；IDAX 开启 DAX，OverlayBD 使用普通页缓存 |
| IDAX 池 | 每代 1 GiB 稀疏窗口，按需分配；保留默认后台写回 |
| 实例来源 | 同一源码镜像的独立可写工作区；不可变基础层由同组实例共享 |
| 缓存 | 每组使用新 VM 和新 upper；组内保留自然访问形成的缓存；基础层在同批次复用 |
| 调频 / KSM | 测量时 performance、KSM 关闭，QEMU `mem-merge=off`；结束后恢复 |
| checkpoint | 每个工作区连续两次；IDAX 先发布内存视图再等待后台持久化；OverlayBD freeze、restack、同步命名快照、thaw |

池窗口是可寻址范围，实际驻留另行采集。两边普通 RAM 均为 3 GiB。当前主机为双路 Xeon Platinum 8562Y+、128 个逻辑 CPU、约 503 GiB RAM；上述亲和性使用 NUMA node 0 的物理核。

## 6 个场景

| 仓库 | 主要修改文件 | 同时运行的 VM |
| --- | --- | --- |
| Prettier #6604 | `src/language-js/needs-parens.js` | 1、4 |
| Sphinx #7590 | `sphinx/domains/cpp.py` | 1、4 |
| Xarray #6992 | `xarray/core/dataset.py` | 1、4 |

每个场景分别运行两个系统，按轮交替先后顺序。正式计时 5 轮；相同负载的内存观测 3 轮。共 60 组计时、36 组内存观测、240 次 VM 启动、480 个持久快照。4 VM 组内同时执行命令和 checkpoint。

每组流程固定为：启动 → 浏览共享源码 → 修改源码 → checkpoint → 添加复现输入 → checkpoint。两个快照都保留到独立读回完成。命令和内容见[负载设计](details/WORKLOADS.md)。

## 版本与输入

运行入口使用当前 `target/release/`、`build/kernel-basic/`、`build/qemu/`，OverlayBD 使用 `build/agentenv-durable-target/`。启动前检查源码与主要构建产物的时间戳；记录 Git 提交号、工作树状态、产物路径、大小和修改时间。

三份输入由 Git 导出任务指定提交的全部受跟踪文件，重新建立可独立使用的 Git 索引和 HEAD。既有工作目录保持原状。每个条件读取相同的冻结命令和字节参考内容，源码文件数、总字节数与完整命令写入 `inputs/<任务>/workload.json`。

首次访问表示新 VM 第一次执行相关命令。后续搜索、读回和恢复后的读取使用已形成的缓存，分别报告。
