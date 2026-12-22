# 首次写回引用历史正文的离线验收

2026-12-19 · Codex · [本轮探索](../EXPLORATION.md) · [第一轮归档](../archive/README.md) · [构建与开关](../../STATUS.md)

**部分通过。文件信息能在 ext4 分配前定位一批父页，宿主能否及时确认并避免首次写入仍未知。保留 C，暂不实现按引用写回。** 先在同一条边核对宿主收到的真实请求、版本保护和首次 Hybrid 写入。保留纯块按内容查找的对照。

## 问题与验收标准

普通缓存已分配，目标是在写回新 LBA 时引用已授权的直接父根正文。要回答文件信息能否比同能力块方案更早确定候选、能否少查清单或少读旧正文、能否安全跳过上层首次正文写入。能在写回前找到摘要候选即可保留研究方向。实际收益还要求对同一版本独立核验、原子提交、失败回退、旧根恢复和净成本证据。

| 核对项 | 结果 | 决定 |
| --- | --- | --- |
| [首次写回时序](SEARCH.md#首次写回前能知道什么) | writers 首条边 181,569 个非零整页中 107,625 个封层匹配。107,601 个能追到首次写满且本层该块首写。四根共 276,783 个满足这些条件 | 保留事后上界。旧 writers 没有逐次内容证据 |
| [提前定位](SEARCH.md) | 独立 branches 四根首次 b 共 867,912 次。317,278 次有父页摘要，267,129 次可在 M 前提示。再要求写满、调用返回、完整转换及本层块首写等条件，余 247,400 次 | 支持提前查找。记录定序无法说明查询是否来得及完成 |
| [同预算对照](budget.csv) | 在全部 868,144 次 b 上，按文件与按块分组各命中 260,363、219,346 次。保留清单后各 298,953、278,800 次，文件侧多取 11,776,240 B 清单 | 有额外候选，尚无成本优势。文件 w 提示另需处理约 347 万次修改 |
| [评分重建](REBUILD.md) | writers 四根 282,828 次父页匹配中，评分占 282,646，工具 174，未知 8。锁定镜像缺少构建脚本监测的目录，同一 VM 内两项评分都重建 | 只支持此类 Ruff 评分产物。缺少原批判脏日志，未证明唯一原因或可避免的写入量 |
| [成本与别名](PROTOCOL.md) | writers 工作盘完成 839,770 页，含 12,763 次同址再写。上层追加逻辑正文 827,007 页。若所有父页匹配都改指，至少 242,640 条重复引用旧偏移 | 需要独立引用表示和生命周期验证。物理占用、旧来源延寿和实际节省未知 |

## 做了什么

- 新增阶段专用[逐事件重建](../scripts/timeline.py)、[前缀检索](../scripts/prefix.py)、[多重引用核对](../scripts/aliases.py)、[离线入口](../scripts/writeback.py)与[时序及预算](../tests/test_history_writeback.py)、[别名](../tests/test_history_aliases.py)测试。生成[示例](examples.csv)、[时序](timeline.csv)、[全盘请求](traffic.csv)、[封层](seals.csv)、[被剪路径](pruned.csv)、[同预算](budget.csv)、[别名](aliases.csv)七张脱敏表。更新[阶段索引](../../README.md)和[开关清单](../../STATUS.md)。
- 从 g1r0 → g2r0 的第一条完整样例及两次反例开始。为检验首条边是否代表修改源码的分支，再查同父 g2r1 及 g2r0 的两个直接后继。第 2、3 波四条被剪路径仅列可见写流。第 1、4 波、不同图与非对齐反例保留[已有敏感性结果](../archive/SEAL.md)，没有把评分重建比例外推到其他负载。
- writers 无法回答早期采样。已有同图 branches 回执具备带有效范围的 w、b 摘要，足以独立复算当时可见的候选，故未新增诊断批次。每批独立核对父清单、游标和子根。只复用第一轮逐根清单预算常数。没有拼接两批页号、倒推早期摘要或用后继读筛选。未改评测、负载、计划、归档或运行路径。

## 输入与验证

两批均为 `opt19-next/integrated` 的常规 C，构建 `6be21be02761…`，镜像 `c3fe344b76ff…`，[Ruff PATR 长图](../../../evaluation/workloads/graphs/ruff-patr-long.json)逻辑摘要 `f78afa5ed5f800f52d7995b3b061ecd7799807b54593e67ab35f6f637ea05476`。每 VM 2 vCPU、8 GiB，组预算 30.5 GiB，录制等待。增量封层、主动交接、DAMON 与空闲页报告开启，KSM 不合并。原批读回 `handoff_mode=0`、`count_writes=N`、`discard_handoff=N`、`discard_sample=0`、`full_overwrite=Y`。两种探针均有扰动，**本轮没有性能测量**。

[写入者回执](../../post-fork-sharing/results/writers/receipts.csv)和[分支回执](../../post-fork-sharing/results/branches/receipts.csv)记录各自 result、来源和节点摘要。两批各 19 路、44 次工具、39 项评分、8 次保存和释放，11 次终验中 7 次通过、4 次预期失败。保留原命令与反馈。沿用[原批校验](../../post-fork-sharing/scripts/measure.py)核实冻结图、运行策略、反馈、RAM 审计、来源摘要、索引、文件 extent 与尾部。对所用事件流逐份核对已发布的模块、元数据和事件摘要，父子游标、命令窗口、漏记与冻结边界。原 C 独立上层、父退出、后继恢复、句柄释放及同机 FLUSH 证据沿用[写入者批](../../post-fork-sharing/results/WRITERS.md)与[分支批](../../post-fork-sharing/results/BRANCHES.md)。未测断电。

### 复算命令

在仓库根用 Bash、系统 Python 3.12、GNU tar 与 zstd。原私有压缩包只读，工作区外另备约 5 GiB 解包空间。下列命令只从分支包提取所需文件。写入者包还可供[重建原因核对](REBUILD.md#只读复核)使用，镜像检查另需原始镜像层。

~~~bash
set -euo pipefail
out=$(mktemp -d /data/idax-history-writeback-XXXXXXXX)
writers="$out/writers"
mkdir "$writers" "$out/branches"
w=/data/idax-writers-EklYc9fF-C/observations.tar.zst
b=/data/idax-branches-9nVjO6s0/ruff-patr-long.tar.zst
echo "6c9e4a81e2ea67f8e4e3d41bd78729faea9639433575fc568e7524dcea9a6bb5  $w" | sudo -n sha256sum -c -
echo "67526f02c89213a0fd74a1b922fe6b6e05db21bc3696809d3d5bed13f86a63a1  $b" | sudo -n sha256sum -c -
sudo -n cat "$w" | tar --zstd --no-same-owner -xf - -C "$writers"
p=replay/ruff-patr-long/C
sudo -n cat "$b" | tar --zstd --no-same-owner -xf - -C "$out/branches" \
    "$p"/{result.json,ram-verified.json,source-trace/,g{2,3}r{0,1}.{json,events}}
/usr/bin/python3 -B -m improvements.history-reuse.scripts.writeback "$out" "$out/tables"
for table in improvements/history-reuse/results/*.csv; do
    cmp "$table" "$out/tables/${table##*/}"
done
~~~

确认没有其他引用后只清理自己创建的 `$out`。输出目录要求不存在。空栏代表该批没有相应证据，不能解释为 0。

## 哪个观察能改变决定

**只补 g1r0 → g2r0 一条自然保存边的宿主确认窗口。** 沿用原图、动作和等待，不增加预热、同步、阻塞或评分捷径。[已有分支探针](../../../evaluation/checkpoint/probes/branches.h)足够记录锁内有效范围和摘要。它不保证从取样到宿主消费期间字节不变，也没有提供引用所需的权限。

1. 在同一个诊断批次内，用请求标识关联页版本、覆盖范围、修改与撤销、M、b、实际加入 bio、Q/J/K 和初始化转换。记录保护开始与结束，在宿主同一时钟记录文件提示到达、完整请求到达、两种候选查找及逐字节复核完成、首次 Hybrid 追加或原位改写。普通写不等候诊断。缺稳定字节、授权或租约时只留摘要上界。
2. 以宿主拿到的实际提交版本和固定父来源为准，分别量化两侧在首次上层写入前能完成的确认，包含失败查询、元数据、冷读、重新验证、CPU 和临时内存。若仍要收到完整请求，只研究少写 Hybrid。若两侧同样晚且成本相当，放弃文件语义优势。若只能封层后确认，停止首次写回路线。
3. 只有出现额外的及时确认或净收益机会，才验证[引用提交与错误恢复](PROTOCOL.md)。先证父退出、两路独立覆盖、再保存、旧根重开、压实和最后一次释放。出现误确认、错读、混代或泄漏就停止。另批计时前须核清新层实占、旧来源保留与 RAM 成本。未比较 Shale 性能。

## 交付检查

~~~bash
evaluation/run.sh test
evaluation/run.sh check
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider improvements/history-reuse/tests \
    improvements/post-fork-sharing/tests evaluation/checkpoint/tests \
    --ignore=evaluation/checkpoint/tests/test_checkpoint_run.py
/usr/bin/python3 -B idaxfs/scripts/check_layout.py
git diff --check
~~~

统一入口 14 项，另选测试 130 项，含本阶段 32 项。最初合成重写序列遗漏写调用返回，被范围校验拒绝，修正夹具并保留原校验。别名夹具初版预期异常类型有误，改为项目实际抛出的 ValueError。第一次目录检查在交付文件齐备前运行，报缺验收和别名表。补齐后复查布局、链接、脚本入口、表格与空白。两次原包复算七表共有列一致，最终输出与交付表逐字节比对。

核对仓库锁定的 14 份计划及涉及阶段的文件，探索原文 SHA-256 为 `8bd24417edc6ae45367accb07a46249e5d2ffc510cade3c146addb22f4311c64`。保留既有工作树和私有回执。全程没有启动 VM、创建快照句柄、挂载、映射设备或构建系统。核对本批进程、打开文件及映射，清理工作区外解包、临时索引和复算副本，约 5.2 GiB。未清理其他批次。
