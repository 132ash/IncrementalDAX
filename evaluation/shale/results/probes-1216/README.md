# 本地原型正确性验证 · 2026-12-16

两条路径均通过了真实 KVM 存储探针、两题的产物读回和两张冻结图的正确性预演。原型使用本机 Firecracker 改造和已有 KVM。整图预演与采样并行，使用独立内存盘，未独占 KSM 和宿主资源，也未用这些回执计算性能差值。正式三方对照单独运行，见[测试入口](../../tests/README.md)。

## 真实冻结图

| 输入 | 每条路径执行的工具 | 保存 / 物理恢复 | 逐路终验结果 | 共享反馈变化 |
|---|---:|---:|---|---:|
| PDF.js · pdf-bpo-01 | 90 | 1 / 4 | 主干失败，三个后继通过 | 0 / 2 |
| Cython · cython-beam-03 | 94 | 7 / 28 | 末轮四路各 11 项测试全部通过 | 0 / 7 |

两个原型的选路摘要和终验均与采样相符。BPO 先恢复主干，主干执行完终验并退出后，另外三路从同一父层并发恢复。Cython 进行了八轮选型、140 次公开评分和 21 次剪枝。两者使用同一因果调度器，模型等待归零，每次保存后保留 100 ms。两张图分别有 8 次和 4 次非共享反馈变化。所有工具退出状态均符合采样，不能把整图核验通过理解成全部工具输出逐字相同。详见[逐图摘要与回执散列](graphs.csv)。

## 文件与映射证据

- [KVM 回执](kvm.csv)记录每条路径 6 次启动。父 VM 创建 4 MiB 文件，并与原有 4 MiB 文件一起通过共享映射改写。三个兄弟分别读到父版本 P，没有看到主干写入的 T。主干再次保存后，它的后继读到了 T。每次均全量检查两份文件字节，核对 statx DAX 属性和独立 upper。
- [产物摘要](artifacts.csv)覆盖 PDF.js 的 gulp 入口与 lock 文件、Cython 的三个扩展。专用诊断在 guest 中做 fsync 和 FIEMAP。宿主在旧父退出后检查所有区间的来源标记，再直接从已封存的父写层重建文件并核验 SHA-256。两个系统各有四个后继实际加载模块，哈希均匹配。Seal 的每个后继都能看到同一封层文件的只读共享映射，blk 的基底、封层及当前写层均核实了 O_DIRECT 标志。内存盘上的标志检查不能推断块设备性能。
- [构建版本](build.json)记录 VMM、内核与改造源码摘要。两个任务均按 2 vCPU、8192 MiB 启动，核对 DAMON 参数、回收线程、页报告配置、继承的 shell PID 和私有 RAM 映射。

## 排查记录

首次跨代探针暴露了 mmap 写入导致的额外磁盘分配，邻近零页可能覆盖仍有效的 lower。现在保存时使用实际私有页标记，并单测显式写零、相邻页和缺失页面。最初两次 PDF.js 预演都跑完 90 个工具，四条路径的终验全部失败。复现日志显示两项 `fetch_stream` 测试因 `getaddrinfo EAI_AGAIN localhost` 失败。修正 guest 的本地回环解析后，重新从冷基底回放，终验与采样一致。未修改任务命令、测试或判分规则。

原始数据在 `evaluation/shale/.artifacts/` 下的 `kvm-1216`、`extents-1216`、`replay-probes-1216`、`beam-probes-1216`，失败记录在 `diagnostics-1216/missing-localhost`。重新核验和生成表格可执行以下命令。

```bash
A=evaluation/shale/.artifacts
/usr/bin/python3 -B -m evaluation.shale.tests.evidence \
  --kvm "$A/kvm-1216" --extents "$A/extents-1216" \
  --graph "$A/replay-probes-1216/frozen/campaign.json" "$A/replay-probes-1216" \
  --graph "$A/beam-probes-1216/frozen/campaign.json" "$A/beam-probes-1216" \
  --out evaluation/shale/results/probes-1216
```
