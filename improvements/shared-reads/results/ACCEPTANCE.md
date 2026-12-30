# IDAX 共享读取验收

2026-12-30 · Codex · [执行计划](../PLAN.md) · 独立工程批 EHYtltIK · [逐文件实测](pages.csv)

**双分支机制验收通过，保留显式实验构建。** 每路实际读到 23,055 个有封存来源的完整页和一个稀疏空洞。新内核在读取时为这些源文件新增 0 个普通缓存页。随后左路改写四个位置，只在对应四页建缓存。右路保留原始内容，未新增普通页。

## 要解决的问题

[C4 诊断](../../../evaluation/test1-e2e/c4/batches/ITKvs5XD/ANALYSIS.md)显示，复制分片时即使能访问同一物理源，旧 I 仍会在各 guest 中为源文件另建普通缓存。这里按**文件身份和页偏移**区分源文件、复制目标和进程匿名页。验收要求源文件的可共享完整页在只读时零普通缓存插入，两个后继命中同版物理页。写入要保留新内容、邻页和另一分支的旧版本。创建副本时目标文件本身已发生写入。

## 实现与边界

[内核补丁](../../../idaxfs/linux/idax/standard-kvm/shared-reads.patch)只由[独立构建器](../../../evaluation/setup/shared_reads_build.py)应用。保留原来的版本校验、脏页优先、写时复制和失效规则。

- 文件到管道的读取走 Linux `copy_splice_read`，经文件的 `read_iter` 解析冷页和已移交页。移除批量 `idax_cache_materialize`。管道拥有短期传输页，数量受可用槽位限制，避免把设备页交给可长期持有或转移页所有权的管道。代价是一次内存复制。走这条路径的 `sendfile`、`copy_file_range` 和用户态复制程序同时受益。
- `POSIX_FADV_WILLNEED`、`readahead(2)` 和文件映射的 `MADV_WILLNEED` 在原预读窗口以内尝试解析整页。IDAX 目录生效的普通文件跳过通用推测性预读，避免一次普通缺页占用相邻的冷源槽位。已有 IDAX 预测保留。该选择也会抑制这些挂载上无法共享的普通文件预读，需关注顺序吞吐。
- 块映射查询单次最多 64 MiB、4,096 个区段。大请求分段激活，每段最多 4,096 页，覆盖单页碎片的情况。对确认未映射的缓冲读，检查文件长度、失效序号和页槽，在锁外向读缓冲区填零。普通页或共享项优先。
- 申请可写权限和实际写入分开。普通读、向量读、共享映射读和私有映射读沿用原共享机制。私有映射修改只改变进程匿名页。写入判据是写操作或写缺页，未进行逐字节新旧比较。失败写、写入相同内容、主动请求写权限预取、旧的非混合映射、不可共享的尾页以及并发改写时的所有回退不在零插入保证内。

## 双分支对照

两套内核使用相同的 Django 镜像作为 ext4 测试环境，运行[确定性文件样例](../tests/guest.py)，不执行 Django 工作负载。每台 1 vCPU、4 GiB，组限 12 GiB，NUMA 0、CPU 8 至 54 偶数核，buffered、guest expedited。两组均为 I，实际使用 `C --handoff indexed`，写入并核验 `handoff_mode=3`、`discard_handoff=Y`，KSM 关闭，FLUSH 审计通过。两组独立制备。图摘要 `a4c5ca7497ef2c8cb3cc30b7d814879b3b16a48831c797e4aca7430d32db23d0`。

| 输入 | 标识 |
| --- | --- |
| 原 I 的 standard-kvm-clear | `0ff3a448c960dfacf6ac724b4d816c2548a397ba717c545e4dc19c04fe4b9548` |
| 新 I 的 standard-kvm-shared-reads | `4612e8e282c3f6dad43017933b91b6692ace4c93fb831d318304ea8e36545d6e` |
| 同一 file_rq 模块 | `3efc522e08f9d68f43f5ef6181e433fa9a047cbf6df6f1dc75093dc79ecfde33` |
| 镜像清单 | `63e2e4d9ac42c73b2504606f895d6030d735885e9c0bacc8a2add11c86166771` |

[执行器](../tests/run.py)在父机写 27 个文件。hot 使用普通写，cold 使用对齐的直接写。父机普通插入和交接各 3,328 页，冷文件无普通插入。保存、父退出后恢复两台 VM。两路先分别校验读取和复制，再同时检查宿主物理帧，最后只由左路改源并检查两路结果。

[复算器](../tests/verify.py)核对图、探针、回执、读写窗口、文件号与代、封存区段、绑定及版本。用普通页插入事件计数，独立匹配 IDAX 读或映射事件，要求两台 VMM 对同一封存偏移连续三次采到相同的宿主物理帧。无遗漏事件。表中读取数均为**每个分支**，两路结果一致。首次普通读和随后的 splice 可以触及同一页，普通插入与共享命中不互斥。

| 纯读阶段 | 原 I 新增普通源页 | 新 I 新增普通源页 |
| --- | ---: | ---: |
| splice、sendfile、copy_file_range，各一冷一热 | 1,536 | 0 |
| 单次管道短读，实际 64 KiB | 16 | 0 |
| 三种显式预读，各一冷一热 | 768 | 0 |
| 单次 65 MiB 读取 | 256 | 0 |
| 稀疏文件读，含空洞及相邻页 | 4 | 0 |
| pread、preadv、映射、MAP_POPULATE、此镜像的 cp -a | 0 | 0 |
| 合计 | 2,580 | 0 |

- 两路合计少插入 5,160 个 4 KiB 普通源页，折合 20.16 MiB。它表示避免的分配量，不能当作峰值下降量。读过且有原生访问和同帧证据的页从 20,478 增至 23,055。空洞无源帧。
- 每路六个复制目标仍各有 256 个普通页，共 1,536 页。逐份校验原文，修改目标后源内容不变。此镜像的 `cp -a` 在原内核已经共享，不能用命令名推断内核路径。此前 C4 的 `cp` 已单独观测到 splice。
- 左路 pwrite 和共享映射各改第 73 页，另有截断后改首部及填补空洞各一页。原 I 已提前私有化其中三页，写阶段只再插入一页。新 I 恰好插入四页。两路重读均正确，混合私有和共享页的管道重读无额外插入。还覆盖未对齐起点、短管道、越过 EOF、持有管道数据期间截断文件，以及跨空洞边界读取。
- 本批带探针，不做速度或正式成本判定。[另一次 C4 无探针整图对比](../../../evaluation/test1-e2e/c4/batches/SDVhpHJd/ACCEPTANCE.md)独立保存，不合并计量。

## 复现与取舍

先按[构建说明](../../../evaluation/setup/README.md#idax-共享读取实验)准备实验内核和本地镜像服务。在仓库根设置 `X` 指向工作区外全新的私有目录，允许服务账户穿越该目录。已保留私有回执的原机只需最后两条命令。

~~~bash
for pair in base:clear final:shared-reads; do
    batch="$X/${pair%:*}"
    sudo -n evaluation/run.sh init "$batch" --guest 1x4096 "--standard-${pair#*:}" buffered --guest-expedited
    evaluation/run.sh prepare "$batch" C django
    numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0 evaluation/run.sh shared-reads "$batch" expanded
done
evaluation/run.sh shared-reads-report "$X/base/reads/expanded" "$X/final/reads/expanded" > "$X/recount.csv"
cmp "$X/recount.csv" improvements/shared-reads/results/pages.csv
~~~

首轮样例两组均通过内容检查，但新 I 仍为空洞本身分配一页。增加空洞处理和写后重读后，重新固定两组扩展样例，各通过一次。保留两轮证据，主表只用扩展样例。另有一次构建因 vmlinux 的时间戳使逐字节比较失败，改为校验已安装父清单、源码、配置及探针摘要。两次制备因目录或内核访问权限不足在派发样例前停止，修正私有目录穿越权限和构建 umask 后完成。预备的 C4 镜像未用于该样例。

继续保留显式选项，默认和正式三图计划不变。回退选用原 clear 安装。[独立 C4 复测](../../../evaluation/test1-e2e/c4/batches/SDVhpHJd/ANALYSIS.md)已出现明显的小块读增加和吞吐退化。下一步优先缩小预读抑制范围，让确认为私有的区间恢复批量读取，验证混合区间的共享页仍然不会被预读私有化。管道复制开销和不可共享尾页占比需另测。本批未做并发破坏性写入压力、断电恢复或独立吞吐基准。

## 核验与清理

两轮均已核验父退出、RAM 层、分支、快照释放和服务清理。已释放样例批的制备与运行层、中间编译树、首版安装、临时镜像服务和目录 ACL。仓外保留精简回执和复算所需事件。最终安装保留在忽略目录。检查项含统一入口、构建特性、清除隔离、复算及只读计划摘要。历史全量回归与在线采样不属于本次改动。
