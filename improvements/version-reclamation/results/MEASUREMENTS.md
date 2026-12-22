# 版本回收的复算口径

2026-12-18 · [验收](ACCEPTANCE.md) · [原计划](../PLAN.md) · [旧布局复算](BASELINE.md) · [设备](COMPACTION.md#设备释放与顺序验证) · [压实](COMPACTION.md) · [文件写入与分组](WRITES.md)

## 输入和构建

- 按[隔离构建说明](../../../evaluation/setup/README.md#版本回收实验)从安装 `6be21be02761d51647922d98189edeb54bbcd128daf6fc9b3e8ff2c68e40951e` 生成 `5068bcf03335c033ef9a0fa8936d10aac9beacafdb2fe6fbfd1ea38ef211db28`。宿主和 guest 分别为 `6.19.9-idax-asb-host`、`6.19.9-idax-asb-guest`，guest 内核 SHA-256 为 `eeb2938038c7b449b602d89b4ac4ccdd39ac75b4a5bbf0dd71454c53a4a42367`。核对实际安装、工具盘、原生块可执行文件、VMM、生成器与输入清单。探针使用配套符号版本，未替换已安装内核。
- 使用[统一入口](../../../evaluation/README.md#版本回收)。每 VM 2 vCPU、8 GiB，Django PATR 片段预算 4 GiB，两个 Ruff 工作负载均为 30.5 GiB。沿用[冻结图](../../file-lifecycle/results/graph.csv)和录制等待。镜像、逻辑图、反馈集合及私有回执摘要见 [runs.csv](runs.csv)。没有新采样、额外等待、预热、同步、驱逐或全盘 trim。
- C 固定 Hybrid、Rust broker、增量封层、自动选择性压实、完整主动安装、DAMON 与空闲页上报。KSM 对本组关闭，起始后备驻留 0 B。Native GC 开启，间隔 1,000 ms，预算 64。VMM 工作盘 Writeback、Async、直接 I/O，实际打开的正文均为 O_DIRECT。guest 脏页后台和前台比例分别为 10、20，bytes 配置为 0，回写与过期间隔为 500、3,000 厘秒。所有组启用 durable flush，恢复范围为同机。独立 RAM 摘要验核位于计时之外。
- 诊断使用 `--versions discard`、`lifecycle` 或 `replay … --trace-layout`。正式组使用 `--versions off|discard|defer|reuse` 和同一条无跟踪回放命令。按[白名单](../../../evaluation/workloads/runner/backends.py)设置并[核验](../../../evaluation/workloads/runner/audit.py)挂载、特性、设备计数、策略、跟踪状态和原 C 的交接开关。每次在新批次开始。切换时保留既有根对应的能力，不能用关闭组恢复已协商释放的设备。

## 事件与提交

锁定的 Linux 源树 `fs/ext4/mballoc.c:6623–6660` 中，挂载启用 discard 且不走事务延期时，`ext4_mb_clear_bb` 同步调用 `ext4_issue_discard`，随后才将范围归还分配器。本批冻结超级块均无日志。日志路径的提交和异步工作另见同文件 3638、4014、6899 行，未实测。ext4 可忽略不支持或记录其他错误，统计只接受已成功的设备操作。释放的授权来自本代工作盘请求。位图、文件删除和 T 的旧 RAM 页通知均不授予块写权限。

短片段设备表保留操作窗口。保存点按事件的分支、快照、冻结事务和 generation 对齐。用[原生请求顺序](../scripts/first_write.py)校验请求数、字节和摘要，按 8 扇区一页更新已释放集合，后写覆盖，重新释放再纳入。范围越界、非整页或缺失记录拒绝复算。无跨代请求队列。按冻结索引逐扇区验证所有最后释放均有显式 ZERO，并与同根分配位相交。文件失效另用 inode、文件代次和页号关联，未将块请求强行归给单一文件。

- [release.csv](release.csv) 的 unique 是至少释放过一次的不同页，overwritten 是最后被写覆盖的页，final_zero 是封层零页。prior_incremental 和 prior_rewritten 分别取两类与父代增量索引的交集。free_indexed 统计仍索引且位图空闲的增量页。[truncate.csv](truncate.csv)仅列能对上父代文件页的截断，不能把两表相加。
- `decisions.csv` 在搬迁前按来源检查活扇区。needed 以本次活页加上父来源最后被撤销的页为基数，减去严格低于 30% 所允许的最大完整页数。它固定同批写入，描述比例门槛，另查低存活来源失效合计至少 32 MiB。实际选择与自动策略须一致。正文和节点各维持 24 槽。
- [迁移审计](../scripts/migration.py)从父索引扣去当代写与释放，按旧来源身份、代次、物理偏移和扇区掩码核验新索引、跳零和复制。见[逐根](migrations.csv)与[同波交集](relocation_pairs.csv)。[双读者](relocation_pfn.csv)只统计同时可见且稳定的宿主页。一次可见、未驻留、普通 RAM 和尾页均不能证明 DAX 共享。没有为命中插入读取。

## 按期退出与成本

每波收支和来源去向取各根的封存来源及发布时实际分配 `st_blocks × 512`，不包含固定镜像。设备、inode 和不可变代次三者标识一个对象，硬链接去重。按波列出在该波退出旧根前后的总量。body_added 分为当代业务上层 business 和压实输出 moved，index_added 是新增的全体节点文件。以迁移输入追溯原始分支，混合输出合列分支名，禁止向多个来源重复收费。old 是原上层，moved 是其仍被保留的搬迁后备。没有继续保存的 VM 已在屏障前退出，它们的临时 I/O 进入整图成本。

按需导出的 `footprint.csv`另计 RAM 和复用清单。诊断扫描服务目录、所属进程的 FD 和映射，逐项查链接数。若已经见到名字和引用全消失，稍后同一编号又被其他名字占用，列入 unidentified，不追认旧版本复活。本次曾出现 12 KiB 的这种重用。outside_roots 包含验核用的托管 RAM 与未归属字节。seen_after 和 seen_next 分别统计退出后仍见及连续留到下一自然波末的原正文。deadline_ms 是两次释放后采样的间隔。正式组只 stat 已发布名字，other_links 记录额外链接数，hints 是清单占用。按本机 ext4 独立文件和硬链接计，不据此推算硬件回收量、整机可用空间或目录项成本。

- 保存点记录一代内成功请求和 VMM、native 累积时间。VMM 含下游和在途排空。freeze、seal、compact、handoff、rehash 是创建过程的不同观测，可能重叠。wait_ms 是搬迁锁等候，含调度。deferred 和 reused 按字节计。正式组 [runs.csv](runs.csv) 中 all_* 还计入未保存路径。first_p50_ms 和 first_p95_ms 对恢复到首条正确工具反馈取分位数。exit_ms 为各 VM 删除时间之和，release_ms 是各根释放调用总时长，verify_ms 为计时后 RAM 内容核验。并行活动耗时不相加计算墙钟。
- [配对差值](comparisons.csv)按候选减对照，百分数除以对照，分母为零留空。w2、w3、w4 各取该波释放后的存量。disk 为增量正文、索引与清单，with_ram 另含托管 RAM。核对第 2 波时看第 3 波末的期限值，另查原始来源是否仍在。末波清空不计探索收益。诊断数据不加入配对。

## 边界和失败记录

- Ruff 短片段 `trunk1` 的操作窗口内 guest 和 ublk 均为 663 笔、12,384 扇区。封层时 VMM 与 native 各为 665 笔、12,400 扇区，窗口外多出 2 笔、16 扇区。不能把两种窗口直接相减作丢失率。`trunk2` 两种窗口均为 2,035 笔、944,776 扇区。未触发实际 FUA 写，保留 FLUSH 和独立故障覆盖。
- 首次正式关闭组在全部命令和释放完成后，原可写上层校验报 `writable native upper shared across VMs`。失败回执 SHA-256 为 `8db7506b23915f75e5858c0d99167794e23b1293700a8b7b056e546cb7b29f27`。离线逐分支复核 105 项命令与反馈，摘要 `dcd72124e401730ef16bc4e4022f45615d6eb7a8916749d08339909896a642b7`，与成功组一致。失败回执只有最后三个事件，无法事后确定冲突的两份文件。整批排除，未恢复为成功数据。
- 原检查将快照从开始至结束作为两代上层的可能重叠区间。封层中释放的上层索引可能在另一根发布前被重用。本机 ext4 的独立小文件验证中，删除后重建索引即重用了同一个 inode 号，`FS_IOC_GETVERSION` 值改变，旁边保留的数据文件值不变。这个结果说明旧检查存在歧义，不能倒推首轮具体原因。
- 重试及全部正式组在派生、保存前、保存后分别核对可写正文和索引的设备号、inode 号及 ext4 的 inode generation，取值后立即关闭 FD。验证同一 VM 上层到封层前身份未变。不同 VM 的可能存活期重叠且同号时，必须两端都采到不同代次。缺证或同代冲突仍失败。upper_inode_reuse 只统计这种重叠时间窗内有证据的编号复用。旧版回执仍按原始身份核对。该实验组须在支持此 ioctl 的本地文件系统运行。

## 本地分层原型

[论文描述](https://arxiv.org/abs/2612.20824)对应的完整实现未取得。用[本地研究原型](../../../evaluation/shale/README.md)的既有安装和[独立校验](../scripts/prototype.py)检查父退出、并发双后继、再次保存和下一代恢复。共享主机全局 KSM 处于开启状态，单独核对每个自有 VMM 执行前后均不允许合并且已合并页数为 0。只验证机制。重跑时先为此次检查建立新的私有目录。

~~~bash
/usr/bin/python3 -B -m pytest -q -p no:cacheprovider evaluation/shale/tests
private=$(mktemp -d /data/idax-prototype-XXXXXXXX)
/usr/bin/python3 -EB -m improvements.version-reclamation.scripts.prototype "$private"
~~~

原型的四次 copy-up 次数为 2、3、3、3。四份私有上层独立，派生按预期复用父 RAM，父 RAM、稀疏上层和索引摘要不变。该原型用 VMM 处理首次写，未实现论文中同等的 KVM 来源路由与批量私有页处理。索引、RAM、上层封存和同步使用本地实现。没有同镜像的整图成本、保留期和持久恢复配对。不能把原型或异机论文数据当作 Shale 的应用基线。

## 摘要与交接成本反证

本批和 opt18 的 server SHA-256 同为 `1d480843a5312ca338c957f5e07d43a1632db5c5c4180d9f795e20a569f85a60`。复算旧 Django PATR 零等待的七次保存。M 和限定交接的 C 启用[流式摘要](../../../IDAX_sandbox/src/agentenv/ram_publish.rs)后分别复用 1,969.22 和 1,998.09 MiB，重复哈希为 0 B。两组的导出时间分别多 2.160 和 2.550 s，CPU 多 2.56 和 4.40 s，完整创建由 6.147、6.057 s 升至 6.648、6.885 s。两份流式回执均有独立 RAM 摘要核验，未将旧控制组当作本批正式数据。流式模式改变写入顺序并增加队列，收益不能按被消除的哈希时间计算。

本批 Ruff 标准释放组相对关闭组的 RAM 增量多 6,973.43 MiB。脏页多 624.59 MiB，经零页处理省去的部分少 6,347.71 MiB，其余包含层格式开销。第 1 波两次保存合计已多 2,304.90 MiB，当时两组均未压实。即使不计标准组 8.96 s 的重复哈希，仍不能解释全部创建差值或 RAM 字节差异。保留独立层验核和普通导出。当前证据无法分离 DAMON、guest 回收、写回时机及调度各自的影响。

~~~bash
sudo -n /usr/bin/python3 -EB - <<'PY'
from evaluation.workloads.runner.ram_verify import validate_audit, validate_timing
from pathlib import Path
import hashlib, json
for variant in ('M', 'M-stream', 'C-limited', 'C-limited-stream'):
    path = Path('/data/idax-opt18/pairs/django-patr') / ('zero-' + variant)
    raw = (path/'result.json').read_bytes()
    run = json.loads(raw)
    assert run['status'] == 'PASS' and run['service_cleanup']['verified']
    assert run['wait'] == 'zero' and run['build_id'].startswith('5e24ac36')
    if variant.endswith("-stream"):
        validate_audit(run, json.loads((path/'ram-verified.json').read_bytes()))
    saves = [e for e in run['events'] if e['kind'] == 'SNAPSHOT']
    for e in saves:
        validate_timing(e, stream=variant.endswith('-stream'))
    print(variant, len(saves), sum(e['create_ns'] for e in saves)/1e9,
          run['host_total_cpu']['usage_usec']/1e6,
          sum(e['timing']['ram_export_ns'] for e in saves)/1e9,
          sum(e['timing']['ram_reused_bytes'] for e in saves)/2**20,
          sum(e['timing']['ram_rehash_bytes'] for e in saves), hashlib.sha256(raw).hexdigest())
PY
~~~

## 完整复算

在仓库根使用保留了私有回执的本机执行。其他机器将各批目录换成自己的结果，去掉 `--reverse` 可只核算首组。下面的比对适用于原完整输入，`candidates.csv` 和 `footprint.csv` 核对[全量摘要](derived.sha256)。已移出的保存点、来源、决策、设备和分波明细与 `9838113c` 对应表比较。输出目录须不存在。按需导出的 `candidates.csv`给出每份非基底来源的选中状态、原始分支和压实前实际长度、存活扇区及槽位。选中后继承自多个来源时按来源集合标记。正式组还核对每次复用对应同一旧来源、同一波另一根已发布的新物理文件及活字节。诊断再查逐扇区对应。反序复核只重复可能改变取舍的两组，按 series 分开，未替换首份结果。

~~~bash
set -euo pipefail
prefix=/data/idax-vr
work=$(mktemp -d /data/idax-recompute-XXXXXXXX)
sudo -n /usr/bin/python3 -EB -m improvements.version-reclamation.scripts.account "$work/out" \
  "$prefix-edge-20261218-112433-3132557" "$prefix-diag-20261218-113210-3187292" \
  "$prefix-off-20261218-115323-3231470" "$prefix-standard-20261218-120254-3251647" \
  "$prefix-defer-20261218-121315-3271859" "$prefix-reuse-20261218-122237-3292207" \
  "$prefix-migration-20261218-125130-3353352" \
  --reverse "$prefix-reuse2-20261218-123229-3312982" "$prefix-standard2-20261218-124149-3333259"
dest="$PWD/improvements/version-reclamation/results"
(cd "$work/out" && sha256sum -c "$dest/derived.sha256")
test "$(find "$work/out" -name '*.csv' | wc -l)" -eq 16
for file in "$work/out"/*.csv; do
    case "${file##*/}" in
        candidates.csv|footprint.csv) ;;
        cohorts.csv|waves.csv|cuts.csv|decisions.csv|devices.csv)
            git show "9838113c:improvements/version-reclamation/results/${file##*/}" | cmp "$file" - ;;
        *) cmp "$file" "$dest/${file##*/}" ;;
    esac
    sudo -n unlink "$file"
done
sudo -n rmdir "$work/out"
rmdir "$work"
~~~

[首次写](WRITES.md)单独复算，已退役分组保留历史表。旧版无迁移脚本及其检查不变。新诊断的清单分配只在正式组轻量采样，旧诊断不设清单。诊断回执中的计时随原始记录导出，不能用作成本组。
