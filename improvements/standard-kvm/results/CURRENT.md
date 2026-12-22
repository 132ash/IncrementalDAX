# 标准 KVM 上的 IDAX 组合与 AgentENV 对照

2026-12-22 · [开关与回退](../../STATUS.md) · [原阶段验收](ACCEPTANCE.md) · [下一阶段测试方案](../../agent-rollout/PLAN.md)

**已有两组五图对照中，IDAX 合计用时分别比 AgentENV 少 2.06% 和 0.12%。** 这支持进入真实任务评测。当前证据来自 4 MiB 文件的分叉小图，不能证明真实 Agent 任务已追平，也不能保证单项写入和冷启动不回退。本次只复核已有回执，未新跑实验。

## 实际运行版本

| 项目 | AgentENV | IDAX |
| --- | --- | --- |
| 本文简称 | A | W，回放时选 C |
| 安装，相对 `IDAX_sandbox/build/` | `fair/upstream` | `standard-kvm-wake/integrated` |
| 构建 ID | `002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b` | `83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33` |
| 批次入口 | `evaluation/run.sh init "$a"` | `evaluation/run.sh init "$c" --standard-wake buffered --guest-expedited` |
| 存储与承诺 | 上游 Unsafe，持久刷盘保证未知 | 根盘 Direct I/O、Writeback，核验 FLUSH。只将 RAM 快照下层设为 buffered |

A、W 共用标准宿主 `6.19.9+`，不依赖宿主私有接口。`W` 沿用[上一轮](LIFECYCLE.md)简称，与早期写回实验的 W 无关。常规集成配置未变。标准宿主回退用新批次 `--host-source off`，该组 B 也不同于上游 A。两臂均按同机恢复评价，未测断电恢复。完整构建过程见[安装说明](../../../evaluation/setup/README.md#冷启动和冻结)。

## 哪些改动实际生效

1. **文件读写与共享。** ext4 先在 guest 普通页缓存私有写入。冻结和写回后封存块版本，确认新根，再将合格的干净页交接给只读来源。Firecracker 通过只读 memslot 映射文件，KVM 处理标准二级缺页。[顺序窗口](../../../idaxfs/linux/idax/standard-kvm/sequential.patch)只对连续位置、正确代次和完整页合并解析，跳转回普通路径。VMM 对已通过检查的 4 至 512 页连续请求给出[预读建议](../../../IDAX_sandbox/src/firecracker-standard/ahead.patch)，配合标准预填。没有在宿主直接改 EPT。
2. **保存和冻结。** [稀疏扫描](../../../IDAX_sandbox/src/firecracker-standard/sparse.patch)按丢弃候选读取页表信息，[按字扫描](../../../IDAX_sandbox/src/firecracker-standard/words.patch)跳过空位图。无法证实时保留正文。[空闲页报告](../../../idaxfs/linux/idax/standard-kvm/report.patch)只跳过确定已经全部报告的链表。guest 开启加速 RCU，冻结、同步、解冻和确认路径不变，可能增加跨 CPU 中断。
3. **RAM 发布与父 VM。** [导出并行回读](../../../IDAX_sandbox/src/agentenv-standard/physical.rs)只对独占的 Raw 临时文件复用已核查摘要，缺口、重叠或身份异常走原重算路径。[冷父首次交接](../../../IDAX_sandbox/src/firecracker-standard/handoff.rs)对核实的只读基底最多提示 64 段、合计 4 MiB，跳过空洞和增量层。保留保存后的校验及父退出屏障。
4. **后继恢复。** [最长连续段优先](../../../IDAX_sandbox/src/firecracker-standard/restore.patch)，每 VM 同步预填总预算仍为 128 KiB。[broker](../../../IDAX_sandbox/src/agentenv-standard/wake.patch)用缓冲方式解析和发布元数据，保留文件同步、重命名、目录同步、版本重绑与重连。镜像转换时仅在原生基底未命中时提交不可变层写回，不在计时回放中重新转换。
5. **其他配套。** 合并了受限的[本机 HTTP](../../../IDAX_sandbox/src/agentenv-standard/local.patch)与[envd 初始化](../../../IDAX_sandbox/src/agentenv-standard/quick.patch)、[冷启键盘应答](../../../IDAX_sandbox/src/firecracker-standard/keyboard.patch)、[精简 guest](../../../evaluation/setup/lean_build.py)和[延迟页描述符初始化等设置](../../../evaluation/setup/slim_build.py)。这些改动随 W 一起测量，未独立分摊收益。

[父 VM 对照](PARENT.md)中，首次保存完成至开始退出的间隔十图合计从 6.617 降到 0.898 秒。[后续十图](LIFECYCLE.md)中，handoff 到 W 的冻结 ioctl 中位从 46.94 降到 1.83 ms，完整写者恢复中位从 172.86 降到 156.08 ms。这两组各有自己的对照，不能当作相对 A 的收益。实际机制核验见 [gate 和 ept-held](lifecycle/gates.csv)。

**未纳入 W** 的有普通基底整体预读、扩大 guest 来源复用窗口、显式 ZERO 覆盖实验、写入布局实验和独立冷映射候选。按需 guest 文件后备页池与原位提交已撤回。没有采用逐层生成时额外提交写回的原型。

## 已有小图复核

两组均为同机 Django 夹具，每臂五个不同输入各一次。顺序 pread、mmap、打乱读各先改一页，连续和随机覆盖各写 512 个 4 KiB 页并 fsync。每图包含首保存、写者恢复和保存、同父两后继恢复与读回。每 VM 2 vCPU、8 GiB，组上限 30.5 GiB，禁 swap、零录制等待，启动前目标后备零驻留。保留慢图。

- **交错批**取 [measurements.csv](lifecycle/measurements.csv) 的 `cold-A` 与 `cold-wake-expedited`。各臂独立制备，按图交错。不引入缺少同期 A 的反序批。
- **分开制备批**取 [preconverted.csv](lifecycle/preconverted.csv) 的 A、W。两臂先制备，依次完整执行 W、A。由同一批私有 result.json 取 [内存字段](lifecycle/preconverted-memory.csv)，按结果 SHA256 关联。表内重复的制备成本每臂只计一次。

| 指标 | 交错 A | 交错 IDAX | 分开制备 A | 分开制备 IDAX |
| --- | ---: | ---: | ---: | ---: |
| 五图总墙钟 s，含启动 | 20.307 | 19.889 | 21.466 | 21.439 |
| 五图扣除各自单次 START 后 s，仅用于拆分 | 13.465 | 11.544 | 14.836 | 11.330 |
| 首保存创建中位 ms | 1164.40 | 576.86 | 1201.73 | 559.32 |
| 增量保存创建中位 ms | 99.55 | 61.62 | 101.60 | 67.89 |
| 写者完整恢复中位 ms | 151.04 | 162.49 | 216.06 | 158.16 |
| 双路恢复跨度中位 ms | 172.11 | 193.00 | 175.52 | 177.00 |
| 五图中最大整组峰值 MiB | 819.49 | 733.36 | 819.94 | 745.31 |
| 五图内存积分合计 GiB·s | 9.405 | 7.909 | 10.224 | 8.353 |

最大峰值分别低 10.5% 和 9.1%，积分分别低 15.9% 和 18.3%。这是服务 cgroup 计费，含缓存、监控窗口和运行时长的影响，不能换算成 DAX 实际共享页数。

| 4 MiB 读窗或 2 MiB 写窗，ms | 交错 A | 交错 IDAX | 分开制备 A | 分开制备 IDAX |
| --- | ---: | ---: | ---: | ---: |
| 顺读左 / 右 | 8.81 / 8.13 | 11.22 / 9.15 | 7.95 / 6.22 | 11.21 / 3.17 |
| mmap 左 / 右 | 8.78 / 7.32 | 10.11 / 6.32 | 10.87 / 12.35 | 10.26 / 1.39 |
| 打乱读左 / 右 | 44.98 / 58.09 | 27.52 / 4.09 | 59.52 / 77.87 | 29.56 / 13.70 |
| 连续覆盖含同步 | 11.55 | 12.72 | 9.85 | 10.76 |
| 随机覆盖含同步 | 17.12 | 13.29 | 10.70 | 22.45 |

保存和打乱读在这两批较快。左路顺读、连续覆盖两批均较慢，随机覆盖方向不一致。双路恢复中位分别高 12.1% 和 0.8%。每项读写每批仅一个样本。**整体接近不代表每项等价。** 按本次目标，保留这些风险，转入整图评测设计，不继续优化[启动长尾](ACCEPTANCE.md#已制备镜像的冷启动复核)。历史阶段原判据和未通过记录保持原意。

## 复算

仓库根只读执行，按图验证两臂输入相等，打印两批耗时、保存与恢复中位、最大峰值及积分。公开表的 GiB·s 已按原采集精度保留。

~~~bash
/usr/bin/python3 -B - <<'PY'
from pathlib import Path
from statistics import median
import csv
base = Path("improvements/standard-kvm/results/lifecycle")
def table(name):
    with (base / (name + ".csv")).open() as f:
        return list(csv.DictReader(f))
memory = {r["result"]: r for r in table("preconverted-memory")}
assert len(memory) == 10
for source, arms in (("measurements", ("cold-A", "cold-wake-expedited")),
                     ("preconverted", ("A", "W"))):
    inputs = {}
    for arm in arms:
        rows = [r for r in table(source) if r["arm"] == arm]
        assert len(rows) == len({r["case"] for r in rows}) == 5
        for r in rows:
            assert inputs.setdefault(r["case"], r["graph"]) == r["graph"]
            if source == "preconverted":
                rec = memory[r["result"]]
                assert (rec["arm"], rec["case"]) == (arm, r["case"])
                r.update(rec)
        assert len(inputs) == 5
        wall = sum(int(r["elapsed_ns"]) for r in rows)
        boot = sum(int(r["start_ns"]) for r in rows)
        phases = ("save_base_ns", "save_writer_ns", "fork_writer_ns", "siblings_ns")
        print(arm, wall / 1e9, (wall - boot) / 1e9,
              *(median(int(r[k]) for r in rows) / 1e6 for k in phases),
              max(int(r["peak_B"]) for r in rows) / 2**20,
              sum(float(r["gib_s"]) for r in rows))
PY
~~~
