# 真实应用复测与证据口径

[只读计划](../../../evaluation/optimization/opt19/NEXT_PLAN.md)保持原样，历史对照已汇入关键证据。批次目录为 `/data/idax-opt19-next`。每个有效单元的私有目录为 `{diagnostic,cost}/应用/组名`，保留 `graph.json`、`result.json`、标准化前的工具回执、监测记录和摘要。集成组另有 `ram-verified.json`，诊断组另有按父代命名的二进制采样。公开 [receipts.csv](receipts.csv) 列出回执摘要、构建、输入、图、反馈与实际开关。公开页表省略 GPA、inode、扇区、正文和页摘要。

## 路径及确认边界

[执行器](../../../evaluation/checkpoint/run.py)从 opt17 原图逐路径取原始对象，保留命令、工作目录、初态、评分、验证、反馈及录制等待，只省去无关分支。在原位置保存，保留两个句柄到最后，逐个检查父 VM 先退出、子 VM 后恢复、最后释放句柄。成本图与诊断图用不同摘要。Ruff 成本图以 trunk2 保存结束。仅对这个声明过的终点，[RAM 核验](../../../evaluation/workloads/runner/vm/ram.py)要求已提交层、保存者退出、释放顺序和无后续恢复，免去不存在的读者设备检查。其余切点仍要求恢复设备证据。诊断增加的 audit 分支无应用命令，放在所有应用调用之后。专用检查均未带进成本试验。

| 应用 | 成本图摘要前缀 | 真实片段 | 组上限 | 诊断附加检查 |
| --- | --- | --- | ---: | --- |
| Django PATR | 544ceadbba6d | g0r2、g1r2 保存，g2r0 与 g2r1 同波 | 4 GiB | 终验后核对两个源文件和可匹配的生成物首页，直接读取 /dev/vdb 对应块，在一个分支页内改 64 B 后复核另一分支，最后恢复 g0r2 与初版 W 旧值比对 |
| Ruff BPO | 7593dfb5c824 | trunk1 离线构建后立刻保存，trunk2 检查和三次评分后保存 | 30.5 GiB | 恢复 trunk2，执行构建产物的版本查询。组合组另按写回阶段各取最早 16 个有扇区证据的样本，在 target 目录按 inode 和代次核对文件页及直接块读 |

每台 VM 2 vCPU、8 GiB。整组使用 cgroup 上限，swap 为 0，KSM 关闭，DAMON、空闲页报告及直接 I/O 开启，无额外空闲回收。每单元验证初始受管后备驻留为零，图内不清缓存，不添加预读、全盘读取、同步或人为等待。冷机创建后各组均用一次独立命令设置并核对实验参数，纳入整图。集成组在后继的常规 guest 取证中还要核对实际模块开关。诊断读取计数、二进制样本和封存来源会改变耗时，诊断数据只用于解释机制。

A 使用上游构建，M 只按需读取，C 主动全量交接。W 启用写入登记、可用的写回映射提示及紧凑传输。T 在 W 上打开定向回收。B 在 W 上仅设置 guest 的 dirty_background_bytes 为 96 MiB，TB 同时启用这两项。背景阈值取历史较小 Ruff 切点写回量 317 MiB 的约三成，明显高于轻量切点。它触发 Linux 后台写回，并非脏页硬上限。保留原有 dirty_ratio、周期、过期时间、ext4 分配和块设备顺序。集成组 /dev/vdb 挂载为无日志，未测量有日志场景。未改宿主 sysctl。

A 使用 6.18.0-agentenv-nestedvirt，VMM 缓存为 Unsafe，刷盘持久性未知。集成组使用 6.19.9-idax-asb-guest 和本轮 Firecracker，缓存为 Writeback，durable_flush 为真。全部墙钟只覆盖同机内存可恢复边界。用户态命令和评分必须按原图返回预期反馈，预期非零退出照常检查。没有执行断电试验，不对跨持久性语义计算加速比。

## 分母与核验

- 历史事件按来源、分支、文件生命周期及命令对齐，方法见[行为分析](behavior.md)。这些是零等待 C 的行为证据，不与本次启动的 inode 或 GPA 直接拼接。
- [旧页处理](../../../idaxfs/linux/idax/native_discard.inc)只在 W 的安装路径启用。每批最多 1,024 个已摘除页，在全局 TLB 同步后重新检查锁、引用、DMA pin、映射、脏页及写回等条件，仅对安装成功的前缀排序合并。一个同步通知最多 252 个范围。普通失败项释放引用，未发出的项不留后台任务。100 ms 截止仅在各次系统调用之间检查，已发出的调用必须返回。
- [VMM 处理](../../../evaluation/setup/next_discard.rs)复制并校验整个描述符，拒绝越界、非私有 DRAM、未对齐、重叠和超额。冷机使用匿名内存丢弃，恢复机用私有匿名页替换私有文件映射。映射失败时若不能确认地址范围仍完整则中止 VM，禁止发布。针对恢复机的 vCPU 过滤规则只增加不超过 4 MiB、读写、私有固定匿名、fd 为 -1、偏移为 0 的 mmap。未关闭 seccomp。
- 暂停复核（[实测版本与现行补丁的区别](../../../evaluation/setup/README.md)）沿用普通空闲页报告，额外记录已成功处理的私有范围。仅这些范围在旧脏位仍存在但 PTE 已空时可以写显式 ZERO，允许 VMA 的 soft-dirty 标记。已驻留、交换或无法读 pagemap 时保留正文。未标记且无变化的洞继承父层。该路径适用于当前私有 DRAM 后端。
- [逐页关联](../../../evaluation/checkpoint/pages.py)按每代摘除序号从 0 开始，Django 全取，Ruff 每 128 页取 1 页。保留所有摘除及安装计数，不把样本外推为全量命中数。独立解析封存 ext4 inode、代次、逻辑页、块树和绑定，将来源摘要与旧页相对照。再按原 GPA 核对暂停清单、RAM 层索引、正文与父层。只有当前层导出非零原正文且未见地址重复或哨兵混淆才计 4,096 B。同值全零正文等无法区分的情形单列。其他地址的应用副本不计。普通和定向报告共享 discarded 标志，不能由它反推本次摘页后普通报告的准确次数。
- [targets.csv](targets.csv) 中安装、通知、确认、超时、等待等取恢复后第一份累计读数的代间差值。samples、held 取即时值，peak_held 是截至该切点的高水位。host_ns 嵌在 wait_ns 内。成本组 [guest.csv](guest.csv) 的每个后继都带父前缀，chain_end 指第二个保存者，只有该行用于两次保存的累计计数。未启用的计数器为零不代表没有活动。
- [请求探针](../../../evaluation/setup/next_io.c)只观测真实根盘。before 从加载或上次解冻开始，drain 从冻结入口到 sync_filesystem，sync 为文件系统同步，finish 到冻结返回。frozen 跨越暂停、封层及恢复，只有 thaw 明确发生在封层后。各函数计时可以嵌套。并行请求服务时间相加不等于阻塞时间。busy 为至少一个在途请求的区间并集。块请求按 issue 阶段归类，重排后重试会多次计入 issued 和 bytes，最终成功请求才计入 successful 和 completed_bytes。Ruff 的额外块图按成功完成阶段标记 4 KiB 盘块，统计同块重复写，含日志和元数据，不能精确等同于同一文件页再脏。历史宿主路径分析可用 `git show 522a9b64:improvements/handoff/results/host-path.md` 查阅。
- 按需导出的 `timeline.csv` 按相对启动时刻记录。create_ns 从发出保存调用到拿到句柄，exit_ns 仅 VM 删除。first_ms 自 FORK 开始到首个符合录制反馈的工具完成，包含录制等待。tools_s 累计所有非等待命令，两子分支可重叠。内存用整组监测的 current 梯形积分与 peak 高水位，按原测量框架用积分除以应用墙钟求平均。每秒保留最高 current 的一项。宿主 I/O 来自组计数，guest I/O 按每代根盘独立 diskseq 的末值合计，包含启动、工具及保存，不含独立 RAM 盘。缺测留空。

## 复算和重放

以下命令只读已结束的原批次。整组回执、关键对照、逐页核账与回归输入保留在本目录。时间线、内存曲线、逐点差值和四张 I/O 明细按需导出，逐份比对[原摘要](derived.sha256)。整理后 `pages.csv.gz` 与原始 `pages.csv` 解压后逐字节比较。旧配置记录使用原始路径，迁移后新批次会产生新的脚本清单。公开表不含地址，原始二进制和私有回执按实验权限保管。

~~~bash
set -euo pipefail
out=$(mktemp -d)
evaluation/run.sh report /data/idax-opt19-next "$out"
evaluation/run.sh behavior /data/idax-opt17 "$out"
dest="$PWD/improvements/handoff/results"
(cd "$out" && sha256sum -c "$dest/derived.sha256")
for file in "$dest"/*.csv "$dest"/behavior_ranges.csv.gz; do
    cmp "$file" "$out/$(basename "$file")"
done
gzip -dc "$dest/pages.csv.gz" | cmp - "$out/pages.csv"
test "$(find "$out" -maxdepth 1 -type f | wc -l)" -eq 25
~~~

重新运行需按[构建前提](../../../evaluation/setup/README.md)配置，再按[分组命令](../../../evaluation/README.md)建立空批次。先检查诊断，成本组保留同一图、等待和镜像。原批次不接受追加。

[批次入口](../../../evaluation/checkpoint/suite.py)冻结版本、参数、图和输入摘要至 `locked.json`。同批次再次运行时只接受已校验成功的回执，不替换已有目录。核验 RAM 时独立读取并哈希已提交文件，计时外做，完成后才释放可丢弃层。清理运行目录前用 `--preserve-mounts` 提取集成组每次冷启动的工作盘挂载证据。A 无串口归档，挂载证据留空。

## 开发偏差

首个 W 诊断因 GCC 将冻结入口尾调到拆分函数而缺少代次，改测两个公开冻结入口后通过。第一版 T 在第二次保存时触发 vCPU 的 mmap 过滤，VM 停止且未发布该切点。服务已停止，回执仍标记一个未释放的逻辑 VM 句柄及一个快照，清理校验为失败。已留存串口和服务日志，未将该轮计入有效数据。修正过滤规则和映射完整性检查后重建 VMM 与集成组镜像缓存，重跑 W 和 T。旧版 W 只提供两个原文件摘要。额外的块图仅在 Ruff 诊断启用，Django 各组均未加载该功能。

| 私有目录 | 回执 SHA-256 | 用途 |
| --- | --- | --- |
| attempts/first-W | 7f64dff800fe329a2f871dd55b6ac670b79bd62a535e561581729315b299c69e | 缺少代次 |
| attempts/v1-W | ed5efd2ae32d452e7c6e1e13832dfd18ad16887864233856aa83fd5fb80846c9 | 旧值对照 |
| attempts/v1-T | 79493324208efbad27cc96517c62162116e437589def79910698b7bacedaa854 | 恢复机过滤器拒绝 |

## 验收与清理

本批次为 2026-12-17 的本机运行。正式计时前生成的 `locked.json` SHA-256 为 `7c7f74446e5ee744de5164f73fdc137d8d5cee4b01344a158cd04251b0a1c0d0`。上游和集成构建摘要、机器内核、图和每组反馈见 [receipts.csv](receipts.csv)。Django 采用完成量修正后的探针，Ruff 采用在此基础上增加可选盘块位图的探针。两版诊断模块 SHA-256 分别为 `c95463068aa9d49b8508424d5e736b7b675bc31d5ab12cc7c41b8947dbd49f87` 和 `32866bfc6bdc26bbd08867f48aff35f51e3eec5dacee7ea2bbc4cd4c75f5385d`。当前源码可在不启用位图的模式下重放 Django。成本组未加载这两个探针，内核逐页采样值为 0。

本阶段历史表核账用 `/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/handoff/tests`，日常开发用 `evaluation/run.sh test`。下列数字记录整理前的原始验证范围，不能用作当前测试数。

原批次共 781 项测试及 414 项子测试通过，另有 3 项 Firecracker 测试通过，覆盖范围校验、丢弃后地址重用及普通页报告。六组诊断和十组正式计时的服务均已退出，快照与 VM 句柄均归零。独立核对了 19 个运行目录的来源，包括上述 3 个开发记录。清理前确认本批无活动挂载、进程占用、打开的运行文件或受管映射。第一版失败回执保留当时的错误状态。

已删除本批私有 runtime、prepared-caches、探针副本、临时复算表、旧开发构建及内核与 VMM 中间产物。仅保留私有回执、故障日志、复算输入和已验证的 opt19-next 集成安装。未清理系统全局缓存。清理后从私有回执和历史归档复算的 25 张数据表逐字节一致。再次校验了构建、锁定输入和原有 opt19 的计划、约束、说明及结果摘要。
