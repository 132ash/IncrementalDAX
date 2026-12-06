# 测试与验证体系（Testing & Verification）

IDAX 的验证覆盖 guest 页缓存、QEMU/KVM 映射与用户态持久化存储服务，由**本地单元测试、提交中断恢复、KASAN/KCSAN 内核检测、端到端 VM 实验**组成。

当前 Round 3 实现已通过 **141 项性能脚本单测、68 项普通单测、29 项 Rust 后端测试**，以及四阶段 guest KASAN、K1/K2/K3 和 24 个正常样本的对照审核。168 组终态文件逐字节一致，记录位于 `idaxfs/results/idax-round3/`。

## 1. 本地单元与存储逻辑测试

本地测试无需启动嵌套 VM，适合在修改 Rust 存储服务、Python 控制器或提示协议后快速回归（在 `idaxfs/` 目录下运行）：

```bash
source env.sh

# 校验补丁与源码准备状态
/usr/bin/python3 linux/idax/prepare.py

# 性能脚本与控制器逻辑单元测试
/usr/bin/python3 -m unittest discover -s performance/scripts/tests -v
/usr/bin/python3 -m unittest discover -s tests/unit -v

# 轻量提示与预映射协议测试
/usr/bin/python3 performance/scripts/lightweight_hints_test.py

# Rust IDAX 存储服务单元测试 (含原位封层、索引与崩溃边界逻辑)
cargo test --features ublk --bin idax-overlaybd
```

上述测试覆盖的核心正确性不变量包括：
- **共享与写隔离**：写时私有化不会污染宿主只读来源或其他共享 VM；
- **别名一致性**：紧凑 `mmap` 窗口与普通 `read`/写路径对同一文件的视图完全一致；
- **提交中断可恢复性**：覆盖发布流程中的 **10 个提交中断边界**，确保任一位置异常退出后均可安全恢复；
- **增量共享与版本回收**：多代 CoW 索引更新、`BlockGC` 保护集合与退出清理无残留。
- **交接策略生命周期**：`handoff_lazy_windows` 在成功和异常路径上恢复原策略，覆盖原策略为 true / false；source-only 检查 sealed FD、来源代次、边界、预读与 FD 所有权。

## 2. 端到端 VM 集成与内核健壮性测试

通过 `demand_fanout_lab.py` 在真实 L2 沙箱 VM 中验证启动、分支保存、恢复与故障注入：

### 基础冒烟与分支流程验证
```bash
/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/basic --systems native --rounds 1 \
  --stage smoke branch
```

### KASAN 内核下的全生命周期与故障注入验证
启用 KASAN 调试内核，重点验证启动生命周期、分支页交接以及 checkpoint 故障恢复是否存在内存越界或 UAF：

```bash
/usr/bin/python3 performance/scripts/demand_fanout_lab.py \
  --output results/validation/kasan \
  --systems native \
  --rounds 1 \
  --profile kasan \
  --stage smoke startup-lifecycle branch checkpoint-faults
```

以上命令在 `idaxfs/` 下运行，输出使用新目录。`--profile kasan` 选择内层 guest 的 KASAN/lockdep 内核；L1 使用 `build/kernel-native-host/arch/x86/boot/bzImage`。当前完整记录为 `results/idax-round3/scoped-kasan/`，四阶段退出码均为 0，日志诊断与 runtime 清理检查通过。KCSAN 通过[构建指南](BUILD.md)单独准备，并用 `--profile kcsan` 运行。

### 标准实验推荐参数组合
在复现论文级配置时，常用的完整策略参数如下（启用 `order=9` 空闲页报告、`4 KiB` 共享下限、`64 KiB` 预读密度阈值与二进制预备目录）：

```bash
--reporting-order 9 \
--reclaim inference \
--descriptors trained \
--source-policy adaptive \
--min-native-bytes 0 \
--dense-hint-bytes 65536 \
--hint-cache on \
--catalog-format prepared-binary \
--omit-empty \
--source-bindings envelope \
--fanout-pipeline auto \
--ram-writeback on \
--catalog-retirement auto \
--catalog-restore reuse
```

## 3. 关键机制微基准入口

对应 [PERFORMANCE.md](PERFORMANCE.md) 中的专项机制实验，可通过以下入口单独复现：

| 入口标识 | 验证机制 |
| :--- | :--- |
| `lightweight-k1` | 当前集合游标查询 vs 历史文件扫描 |
| `lightweight-k2-c1` / `s1` / `c7` / `s7` | 紧凑 `mmap` 窗口与小文件短期 `read` 窗口（单 VM 与 7 VM 对比） |
| `lightweight-k3` | 增量共享与多代 CoW 索引更新及有界 `BlockGC` |

当前 K2 使用 `lightweight-k2-s7`、七个 VM、两轮反向顺序；冷 mmap 中位数为 **354.965 ms**，描述元数据 **0.500 MiB/VM**，退出后注册页为 **0**。K1/K3 各执行一次，覆盖内容读回、旧版本重放与来源 PFN 一致性。详细数值见[机制结果](../../idaxfs/performance/data/mechanisms/README.md)。

## 4. 性能采样与诊断

正常 Canary 测量耗时、CPU 和 PFN；独立 `--cpu-profile` 采集 guest/Host 函数与 Host 调用栈，`--checkpoint-diagnostic` 记录交接阶段，`prefault_profile=true` 输出逐次来源和窗口事件。事件时钟使用 `CLOCK_MONOTONIC`，EPT 页数按实际 present 叶项覆盖统计。运行命令与数据批次见[性能实验指南](../../idaxfs/performance/TESTING.md)。
